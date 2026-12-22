"""The optional login and API key (app/auth.py)."""
import os
import stat
import tempfile

_TMP = tempfile.mkdtemp(prefix="tb-test-")
os.environ.setdefault("TAKEBACK_DATABASE_URL", f"sqlite:///{_TMP}/test.db")
os.environ.setdefault("TAKEBACK_DATA_DIR", _TMP)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import auth as auth_module  # noqa: E402
from app.auth import SESSION_COOKIE, Auth, AuthConfigError, auth, safe_next  # noqa: E402
from app.config import Settings  # noqa: E402
from app.main import app  # noqa: E402

LOGIN = {"username": "jo", "password": "pässword"}
KEY = {"Authorization": "Bearer key-123"}


def configure(tmp_path, **values):
    auth.__init__(Settings(data_dir=str(tmp_path), **values))


@pytest.fixture(autouse=True)
def restore():
    yield
    auth.__init__(Settings())


@pytest.fixture
def client(tmp_path):
    configure(tmp_path, auth_username="jo", auth_password="pässword", api_key="key-123")
    return TestClient(app, follow_redirects=False)


def test_open_by_default(tmp_path):
    configure(tmp_path)
    c = TestClient(app, follow_redirects=False)
    assert c.get("/").status_code == 200
    assert c.get("/api/items/").status_code == 200
    assert c.get("/login").status_code == 404
    assert "/logout" not in c.get("/").text
    assert not (tmp_path / "db" / "session.key").exists()


@pytest.mark.parametrize("values", [{"auth_username": "jo"}, {"auth_password": "x"}, {"api_key": ""}, {"api_key": " \n"},
                                    {"auth_username": "jo", "api_key": "k"}])
def test_half_a_configuration_refuses_to_start(tmp_path, values):
    with pytest.raises(AuthConfigError):
        Auth(Settings(data_dir=str(tmp_path), **values))


@pytest.mark.parametrize("path", ["/", "/imports", "/browse", "/media/1/photo.jpg", "/docs", "/openapi.json", "/loginx", "/staticx"])
def test_everything_is_guarded(client, path):
    r = client.get(path)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/login?next=")


def test_what_stays_reachable(client):
    assert client.get("/login").status_code == 200
    assert client.get("/static/style.css").status_code == 200
    # A path that only starts like the public one does not get through.
    assert client.get("/static/../imports").status_code in (303, 404)
    assert client.get("/static/%2e%2e/imports").status_code in (303, 404)


def test_login_logout_round_trip(client):
    r = client.post("/login", data={**LOGIN, "next": "/browse?q=a"})
    assert (r.status_code, r.headers["location"]) == (303, "/browse?q=a")
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "secure" not in cookie
    page = client.get("/")
    assert page.status_code == 200 and "/logout" in page.text
    assert client.get("/login").status_code == 303
    client.post("/logout")
    assert client.get("/").status_code == 303


def test_cookie_is_secure_behind_a_tls_proxy(client):
    r = client.post("/login", data=LOGIN, headers={"X-Forwarded-Proto": "https"})
    assert "secure" in r.headers["set-cookie"].lower()


@pytest.mark.parametrize("data", [{}, {"username": "jo", "password": "no"}, {"username": "no", "password": "pässword"}])
def test_wrong_credentials(client, data):
    r = client.post("/login", data=data)
    assert r.status_code == 401 and "set-cookie" not in r.headers


def test_repeated_failures_are_throttled_then_forgotten(client, monkeypatch):
    for _ in range(auth_module.MAX_FAILURES):
        assert client.post("/login", data={"username": "jo", "password": "no"}).status_code == 401
    assert client.post("/login", data=LOGIN).status_code == 429
    now = auth_module.time.monotonic()
    monkeypatch.setattr(auth_module.time, "monotonic", lambda: now + auth_module.FAILURE_WINDOW + 1)
    assert client.post("/login", data=LOGIN).status_code == 303


def test_forged_expired_and_stale_sessions(client, tmp_path, monkeypatch):
    good = auth.new_session()
    assert auth.valid_session(good)
    expires, signature = good.split(".")
    for bad in (None, "", ".", "x", f"{int(expires) + 1}.{signature}", f"{expires}.", f"{expires}.é", f"-1.{auth._sign('-1')}"):
        assert not auth.valid_session(bad), bad
    now = auth_module.time.time()
    monkeypatch.setattr(auth_module.time, "time", lambda: now + auth_module.SESSION_SECONDS + 1)
    assert not auth.valid_session(good)
    monkeypatch.undo()
    configure(tmp_path, auth_username="jo", auth_password="pässword")  # a restart keeps sessions
    assert auth.valid_session(good)
    configure(tmp_path, auth_username="jo", auth_password="changed")  # a new password ends them
    assert not auth.valid_session(good)


def test_signing_secret_is_private(client, tmp_path):
    path = tmp_path / "db" / "session.key"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_api_key_reads_the_api_and_nothing_else(client):
    assert client.get("/api/items/").status_code == 401
    assert client.get("/api/items/", headers=KEY).status_code == 200
    assert client.get("/api/items/", headers={"Authorization": "bearer key-123"}).status_code == 200
    for bad in ("Bearer nope", "Bearer", "Basic key-123", "key-123", "Bearer "):
        assert client.get("/api/items/", headers={"Authorization": bad}).status_code == 401, bad
    assert client.post("/api/imports/", headers=KEY).status_code == 401
    assert client.get("/imports", headers=KEY).status_code == 303
    assert client.get("/media/1/x.jpg", headers=KEY).status_code == 303


def test_no_api_key_configured_accepts_none(tmp_path):
    configure(tmp_path, auth_username="jo", auth_password="x")
    c = TestClient(app, follow_redirects=False)
    assert c.get("/api/items/", headers={"Authorization": "Bearer "}).status_code == 401


def test_api_key_alone_leaves_the_pages_to_the_auth_proxy(tmp_path):
    configure(tmp_path, api_key="key-123\n")  # as mounted from a file
    c = TestClient(app, follow_redirects=False)
    # The pages, and what they post to, are the proxy's to guard.
    for path in ("/", "/imports", "/browse", "/docs", "/static/style.css"):
        assert c.get(path).status_code == 200, path
    assert "/logout" not in c.get("/").text and c.get("/login").status_code == 404
    assert c.post("/imports/999/delete").headers["location"] != "/login"
    # /api/ may be let through by the proxy: only the key opens it, to read.
    assert c.get("/api/items/", headers=KEY).status_code == 200
    for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": "Bearer "},
                    {"X-authentik-username": "jo", "Remote-User": "jo"}):
        assert c.get("/api/items/", headers=headers).status_code == 401, headers
    for headers in ({}, KEY):
        assert c.delete("/api/imports/999", headers=headers).status_code == 401
        assert c.post("/api/sync/influxdb", headers=headers).status_code == 401
    assert not (tmp_path / "db" / "session.key").exists()


def test_guard_and_router_read_the_same_path(tmp_path):
    configure(tmp_path, api_key="key-123")
    c = TestClient(app, follow_redirects=False, root_path="/takeback")
    assert c.get("/takeback/api/items/").status_code == 401
    assert c.get("/takeback/api/items/", headers=KEY).status_code == 200
    configure(tmp_path, auth_username="jo", auth_password="x")
    c = TestClient(app, follow_redirects=False)
    for host in ("x/static/", "x/login?", "x/login#"):
        assert c.get("/imports", headers={"Host": host}).status_code == 303, host


def test_htmx_and_form_posts_are_sent_to_the_login_page(client):
    r = client.get("/imports/1/status", headers={"HX-Request": "true"})
    assert r.status_code == 401 and r.headers["hx-redirect"] == "/login"
    assert client.post("/imports/1/delete").headers["location"] == "/login"


@pytest.mark.parametrize("target, expected", [
    ("/browse?q=a", "/browse?q=a"), ("", "/"), (None, "/"), ("https://evil.example", "/"), ("//evil.example", "/"),
    ("/\\evil.example", "/"), ("/\t/evil.example", "/"), ("javascript:alert(1)", "/"), ("/login?next=/", "/")])
def test_next_never_leaves_the_app(target, expected):
    assert safe_next(target) == expected


def test_login_page_language_and_escaping(client):
    page = client.get('/login?next=/"><script>x', headers={"Accept-Language": "en"}).text
    assert "Sign in" in page and "<script>x" not in page
