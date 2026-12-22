"""Optional login and API key.

Off by default: with nothing configured Takeback behaves as it always has, and
an auth proxy in front of it stays a perfectly good setup. The login and the
key are independent, so each works with or without the other:

- `TAKEBACK_AUTH_USERNAME` / `TAKEBACK_AUTH_PASSWORD`: a login page guards
  everything -- pages, `/media` (the imported files themselves), `/api`, the
  OpenAPI docs. Only `/login` and `/static` stay reachable.
- `TAKEBACK_API_KEY`: lets a script read `/api/` with
  `Authorization: Bearer <key>`. Read only (GET and HEAD), and `/api/` only: a
  key left in some other app's configuration can neither import, nor
  delete, nor browse the pages. Without the login, the pages are left to the
  auth proxy (Authentik, Authelia...) and `/api/` answers to the key alone, so
  the proxy can let `/api/` through. The pages never call it.

There is one account and no user table: the app has a single owner. A session
is a signed expiry date in a cookie, so nothing is stored server side. The
signing key mixes a random secret kept next to the database with the
credentials: changing the password signs every browser out.
"""
import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Deque, Dict, Optional
from urllib.parse import quote, urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from app.config import Settings, settings

logger = logging.getLogger(__name__)

SESSION_COOKIE = "tb-session"
SESSION_SECONDS = 30 * 24 * 3600
PUBLIC_PREFIXES = ("/static/",)
API_PREFIX = "/api/"
LOGIN_PATH = "/login"

# Failed logins allowed per client address and per window.
MAX_FAILURES = 5
FAILURE_WINDOW = 60.0


class AuthConfigError(RuntimeError):
    """A half-configured login: refusing to start beats silently staying open."""


def route_path(request: Request) -> str:
    """The path the router will match. Not `request.url.path`, which is rebuilt
    from the Host header and keeps uvicorn's `--root-path`: a guard reading
    another path than the router could be talked past."""
    path, root = request.scope["path"], request.scope.get("root_path", "").rstrip("/")
    return path[len(root):] if root and path.startswith(root + "/") else path


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


class Auth:
    def __init__(self, config: Settings):
        self.username = config.auth_username or ""
        self.password = config.auth_password.get_secret_value() if config.auth_password else ""
        # Stripped: a key mounted from a file often ends with a newline.
        self.api_key = config.api_key.get_secret_value().strip() if config.api_key is not None else ""
        if bool(self.username) != bool(self.password):
            raise AuthConfigError("TAKEBACK_AUTH_USERNAME and TAKEBACK_AUTH_PASSWORD go together: set both or neither.")
        if config.api_key is not None and not self.api_key:
            # The proxy may be letting /api/ through, counting on the key.
            raise AuthConfigError("TAKEBACK_API_KEY is empty: give it a value, or unset it.")
        self.enabled = bool(self.password)
        self._key = self._signing_key(Path(config.data_dir) / "db" / "session.key") if self.enabled else b""
        self._failures: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _signing_key(self, path: Path) -> bytes:
        try:
            secret = path.read_bytes()
        except FileNotFoundError:
            secret = b""
        if len(secret) < 32:
            secret = secrets.token_bytes(32)
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(secret)
        # Slow on purpose, once per start: a leaked cookie and session.key must
        # not make the password cheap to guess.
        return hashlib.scrypt(f"{self.username}\0{self.password}".encode(), salt=secret, n=2**14, r=8, p=1, dklen=32)

    # -- Sessions --

    def _sign(self, expires: str) -> str:
        return hmac.new(self._key, expires.encode(), hashlib.sha256).hexdigest()

    def new_session(self) -> str:
        expires = str(int(time.time()) + SESSION_SECONDS)
        return f"{expires}.{self._sign(expires)}"

    def valid_session(self, cookie: Optional[str]) -> bool:
        expires, _, signature = (cookie or "").partition(".")
        if not _same(signature, self._sign(expires)):
            return False
        return expires.isdecimal() and int(expires) > time.time()

    # -- Credentials --

    def valid_login(self, username: str, password: str) -> bool:
        # Both compared, always: a wrong username must not answer faster.
        user_ok, password_ok = _same(username, self.username), _same(password, self.password)
        return user_ok and password_ok

    def valid_api_key(self, request: Request) -> bool:
        if not self.api_key or request.method not in ("GET", "HEAD") or not route_path(request).startswith(API_PREFIX):
            return False
        scheme, _, key = request.headers.get("authorization", "").partition(" ")
        return scheme.lower() == "bearer" and _same(key.strip(), self.api_key)

    # -- Throttling --

    def _recent(self, client: str) -> Deque[float]:
        failures = self._failures[client]
        while failures and failures[0] < time.monotonic() - FAILURE_WINDOW:
            failures.popleft()
        return failures

    def throttled(self, client: str) -> bool:
        with self._lock:
            blocked = len(self._recent(client)) >= MAX_FAILURES
            if not self._failures[client]:
                del self._failures[client]
            return blocked

    def failed(self, client: str) -> None:
        with self._lock:
            self._recent(client).append(time.monotonic())
        logger.warning("Failed login from %s", client)

    # -- Requests --

    def allows(self, request: Request) -> bool:
        path = route_path(request)
        if self.valid_api_key(request):
            return True
        if not self.enabled:
            # The pages are the proxy's to guard; a key, once set, still closes /api/.
            return not (self.api_key and path.startswith(API_PREFIX))
        return (path == LOGIN_PATH or path.startswith(PUBLIC_PREFIXES)
                or self.valid_session(request.cookies.get(SESSION_COOKIE)))


auth = Auth(settings)


def safe_next(target: Optional[str]) -> str:
    """Where to go after the login: a path of this app, never another site
    ("//evil.example" and "/\\evil.example" are both absolute to a browser)."""
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target \
            or any(ord(c) < 32 for c in target):
        return "/"
    parts = urlsplit(target)
    if parts.scheme or parts.netloc or parts.path == LOGIN_PATH:
        return "/"
    return "/" + target.lstrip("/")  # one leading slash, whatever came before


def refuse(request: Request) -> Response:
    """The answer to a request with no valid session or key."""
    if route_path(request).startswith(API_PREFIX):
        return JSONResponse({"detail": "Authentication required"}, status_code=401,
                            headers={"WWW-Authenticate": "Bearer"})
    if request.headers.get("hx-request"):
        # htmx would swap the login page into a fragment: send the whole page there.
        return Response(status_code=401, headers={"HX-Redirect": LOGIN_PATH})
    if request.method not in ("GET", "HEAD"):
        return RedirectResponse(LOGIN_PATH, status_code=303)
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(f"{LOGIN_PATH}?next={quote(target, safe='')}", status_code=303)


def is_https(request: Request) -> bool:
    """Whether the browser reached us over HTTPS, a TLS-terminating proxy included."""
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"
