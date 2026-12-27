import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app import anonymize, i18n, limits, processing, scheduler
from app.__version__ import __version__
from app.auth import auth, refuse
from app.config import settings
from app.database import init_db, imports_dir
from app.routers import web, platform, imports_api, items_api, login, sync_api

logging.basicConfig(
    level=logging.DEBUG if settings.debug else logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)

init_db()
# Imports cut off by the previous run's end would show "en cours" forever.
processing.recover_interrupted_imports()
# Likewise an anonymization: its page would poll forever, with no way to restart it.
anonymize.recover_interrupted_jobs()
# Sinks (InfluxDB) run in a background thread, only when configured.
scheduler.start()

app = FastAPI(
    title=settings.app_name,
    version=__version__,
    description="Import, parse and browse your personal data exports (Facebook, Instagram, Google Takeout, Amazon, LinkedIn, Seazon...).",
)


@app.middleware("http")
async def _require_login(request: Request, call_next):
    """Guards every route and both static mounts, /media included, when a login
    is configured; `/api/` alone when only a key is. Declared before the locale
    middleware, so it runs inside it: the login page is served in the visitor's
    language."""
    return await call_next(request) if auth.allows(request) else refuse(request)


@app.middleware("http")
async def _same_site_writes(request: Request, call_next):
    """Refuses a write sent by another site's page. The app's own pages send
    "same-origin", scripts (curl) send nothing: neither is concerned."""
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("sec-fetch-site") == "cross-site":
        return JSONResponse({"detail": "Requête refusée : elle vient d'un autre site."}, status_code=403)
    return await call_next(request)


@app.middleware("http")
async def _resolve_locale(request: Request, call_next):
    """Pick the language for this request once, before any handler renders.

    `?lang=` wins for a single request, then the `tb-lang` cookie a language
    switch would set, then the browser's `Accept-Language`, then
    `TAKEBACK_LANG`. See app/i18n.py."""
    i18n.set_locale(i18n.negotiate(
        accept_language=request.headers.get("accept-language"),
        explicit=(request.query_params.get(i18n.LANG_PARAM)
                  or request.cookies.get(i18n.LANG_COOKIE)),
        default=settings.lang,
    ))
    return await call_next(request)


class ImportedFiles(StaticFiles):
    """The files of the imports. A page held by an export is shown without its
    scripts, apart from the app: it is served with a sandbox policy."""

    _ACTIVE_TYPES = ("text/html", "application/xhtml", "image/svg", "text/xml", "application/xml")

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        if (response.media_type or "").startswith(self._ACTIVE_TYPES):
            response.headers["Content-Security-Policy"] = "sandbox"
        return response


app.add_middleware(limits.BodyLimit)
app.mount("/static", StaticFiles(directory="static"), name="static")
app.mount("/media", ImportedFiles(directory=str(imports_dir())), name="media")

app.include_router(login.router)
app.include_router(web.router)
app.include_router(platform.router)
app.include_router(imports_api.router)
app.include_router(items_api.router)
app.include_router(sync_api.router)
