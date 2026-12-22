"""The login page, only served when a login is configured (app/auth.py)."""
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.auth import LOGIN_PATH, SESSION_COOKIE, SESSION_SECONDS, auth, is_https, safe_next
from app.templating import templates

router = APIRouter(include_in_schema=False)


def _page(request: Request, next_path: str, error: str = "", status_code: int = 200):
    return templates.TemplateResponse(request, "login.html", {"next": next_path, "error": error},
                                      status_code=status_code, headers={"Cache-Control": "no-store"})


@router.get(LOGIN_PATH, response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    if not auth.enabled:
        raise HTTPException(status_code=404)
    if auth.valid_session(request.cookies.get(SESSION_COOKIE)):
        return RedirectResponse(safe_next(next), status_code=303)
    return _page(request, safe_next(next))


@router.post(LOGIN_PATH, response_class=HTMLResponse)
def login(request: Request, username: str = Form(""), password: str = Form(""), next: str = Form("/")):
    if not auth.enabled:
        raise HTTPException(status_code=404)
    client = request.client.host if request.client else "unknown"
    if auth.throttled(client):
        return _page(request, safe_next(next), "login.throttled", 429)
    if not auth.valid_login(username, password):
        auth.failed(client)
        return _page(request, safe_next(next), "login.failed", 401)
    response = RedirectResponse(safe_next(next), status_code=303)
    response.set_cookie(SESSION_COOKIE, auth.new_session(), max_age=SESSION_SECONDS, httponly=True,
                        samesite="lax", secure=is_https(request))
    return response


@router.post("/logout")
def logout():
    response = RedirectResponse(LOGIN_PATH if auth.enabled else "/", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response
