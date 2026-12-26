"""Browser sign-in for a token-protected API (api.auth_token).

A browser cannot send `Authorization: Bearer`, so /login takes the token
once (from its form, or as `/login?token=...`) and sets a session cookie
the auth middleware accepts like the header: HttpOnly (page scripts cannot
read it), SameSite=Strict (other sites' pages cannot send it) and Secure
over https. Its value is derived from the token (api/auth.py:session_value),
so changing the token signs every browser out.
"""

import hmac
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from api.auth import SESSION_COOKIE, session_value

router = APIRouter(include_in_schema=False)

SESSION_DAYS = 7
_DEFAULT_NEXT = "/dashboard"


def _safe_next(target: str | None) -> str:
    """A path on this site to return to; anything else (another host,
    `//host`, a backslash or control character a browser may rewrite into
    one, a scheme) becomes the dashboard."""
    if (not target or not target.startswith("/") or target.startswith("//")
            or any(c == "\\" or ord(c) < 32 for c in target)):
        return _DEFAULT_NEXT
    return target


def _form(request: Request, next_: str, error: str | None = None, status: int = 200,
          recheck: str | None = None):
    return request.app.state.templates.TemplateResponse(
        request, "login.html", {"next": _safe_next(next_), "error": error, "recheck": recheck},
        status_code=status)


def _signed_in(request: Request) -> bool:
    supplied = request.cookies.get(SESSION_COOKIE, "").encode()
    return hmac.compare_digest(supplied, session_value(request.app.state.auth_token).encode())


def _sign_in(request: Request, supplied: str, next_: str):
    token = request.app.state.auth_token
    if not hmac.compare_digest(supplied.encode(), token.encode()):
        return _form(request, next_, "That token is not right.", status=401)
    resp = RedirectResponse(_safe_next(next_), status_code=303)
    resp.set_cookie(SESSION_COOKIE, session_value(token), max_age=SESSION_DAYS * 86400,
                    path="/", httponly=True, samesite="strict",
                    secure=request.url.scheme == "https")
    return resp


@router.get("/login")
def login_page(request: Request, next: str = _DEFAULT_NEXT, token: str | None = None,
               check: int = 0):
    if not request.app.state.auth_token:
        return RedirectResponse(_safe_next(next), status_code=303)
    if token is not None:
        # The redirect drops the token from the address bar.
        return _sign_in(request, token, next)
    if _signed_in(request):
        return RedirectResponse(_safe_next(next), status_code=303)
    # SameSite=Strict keeps the cookie off a navigation that started on
    # another site (a link in a chat message), redirects included. One
    # reload started by this page is same-site and carries it.
    recheck = None if check else "/login?" + urlencode({"next": _safe_next(next), "check": 1})
    return _form(request, next, recheck=recheck)


@router.post("/login")
async def login_submit(request: Request):
    form = parse_qs((await request.body()).decode("utf-8", "replace"))
    next_ = form.get("next", [_DEFAULT_NEXT])[0]
    if not request.app.state.auth_token:
        return RedirectResponse(_safe_next(next_), status_code=303)
    return _sign_in(request, form.get("token", [""])[0], next_)
