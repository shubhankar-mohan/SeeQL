"""Optional token auth and a same-origin check for the HTTP API (P0-8).

The API ships with no auth by default and binds 0.0.0.0 — fine on a private
network, a liability once the container's port is published. `resolve_auth_token`
reads `api.auth_token` (treating an unsubstituted ${VAR} placeholder as unset,
the project-wide convention — see agent/llm_agent.py::_cfg_value). Until a
real token is configured, `BearerTokenMiddleware` is never installed.

`SameOriginMiddleware` is always installed: a state-changing request (POST,
PUT, PATCH, DELETE) whose Origin (else Referer) header names another site is
refused, so a web page cannot make a dashboard user's browser trigger a
collection, an LLM analysis or a test alert. A request with neither header
(curl, scripts, scrapers) is not a browser page and goes through.

Once a token is configured, every state-changing request needs it, either
as `Authorization: Bearer <token>` or as the session cookie /login sets.
With `api.protect_reads` every read needs it too. `/health`, `/metrics`,
`/static/*` and `/login` always stay open, and `/webhooks/*` stays open
because it has its own per-provider HMAC authentication (external providers
never send a bearer token).
"""

import hashlib
import hmac
import logging
import re
from urllib.parse import urlencode, urlsplit

from fastapi.responses import JSONResponse, RedirectResponse

logger = logging.getLogger(__name__)

OPEN_PATHS = {"/health", "/metrics", "/login"}
# /webhooks/* authenticates via per-provider HMAC signatures
# (api/webhook_routes.py) — external providers never send a bearer token, so
# layering the token gate (or the browser origin check) on top only rejects
# real webhooks with no security gain.
OPEN_PREFIXES = ("/static/", "/webhooks")
STATE_CHANGING = {"POST", "PUT", "PATCH", "DELETE"}
SESSION_COOKIE = "seeql_session"


_PLACEHOLDER = re.compile(r"\$\{[^}]*\}")


def configured_secret(value) -> str | None:
    """A secret or token from config, or None when it is not really set.

    The config loader keeps an unsubstituted ${VAR} placeholder as literal
    text, and that text is public (it ships in settings.yaml), so any value
    still holding a placeholder counts as unset, as does an empty string.

    Guards against a non-string value: an unquoted all-numeric YAML token
    (`auth_token: 483920104857`) parses as an int, which would later blow up
    `hmac.compare_digest(str, int)` with a TypeError (500 on every request).
    Anything that isn't a str is treated as unset."""
    if not isinstance(value, str) or _PLACEHOLDER.search(value):
        return None
    return value or None


def resolve_auth_token(api_config: dict | None) -> str | None:
    """Read `auth_token` from an `api:` config dict; see configured_secret."""
    return configured_secret((api_config or {}).get("auth_token"))


def session_value(token: str) -> str:
    """The /login cookie's value: derived from the token, so the cookie never
    holds the token itself and changing the token signs every browser out."""
    return hmac.new(token.encode(), b"seeql-session-v1", hashlib.sha256).hexdigest()


def _cookie(headers: dict, name: bytes) -> bytes:
    for part in (headers.get(b"cookie") or b"").split(b";"):
        key, sep, value = part.strip().partition(b"=")
        if sep and key == name:
            return value
    return b""


def _host_of(url: str) -> str | None:
    """`host[:port]` of an http(s) URL, lower-case, default port dropped;
    None when the value is not one (`null`, garbage)."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    if port is not None and port != (443 if parts.scheme == "https" else 80):
        host += f":{port}"
    return host


class SameOriginMiddleware:
    """Refuse a state-changing request that a browser sent from another site.

    The browser names the page a request came from in Origin (else Referer);
    that host must be this server's: the Host header, the X-Forwarded-Host a
    reverse proxy sets (a page cannot set either on a cross-site request), or
    one of `api.trusted_origins`. The scheme is not compared, because behind a
    TLS-terminating proxy the app itself is reached over plain http. A request
    with neither header is not a browser page and is let through; the token
    check, if configured, still applies to it."""

    def __init__(self, app, trusted_origins=()):
        self.app = app
        self.trusted = {h for h in map(_host_of, trusted_origins or ()) if h}

    async def __call__(self, scope, receive, send):
        if (scope["type"] == "http" and scope.get("method") in STATE_CHANGING
                and not scope.get("path", "").startswith("/webhooks")):
            headers = dict(scope.get("headers") or [])
            source = headers.get(b"origin") or headers.get(b"referer")
            if source is not None and not self._same_site(source, headers):
                resp = JSONResponse(
                    {"error": "cross-origin request refused: the Origin/Referer "
                              "header names another site"}, status_code=403)
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)

    def _same_site(self, source: bytes, headers: dict) -> bool:
        host = _host_of(source.decode("latin-1"))
        if host is None:
            return False
        ours = set(self.trusted)
        for name in (b"host", b"x-forwarded-host"):
            for value in (headers.get(name) or b"").decode("latin-1").split(","):
                value = value.strip().lower()
                if value:
                    ours.add(value)
                    ours.add(re.sub(r":(80|443)$", "", value))
        return host in ours


class BearerTokenMiddleware:
    """Token auth, installed once api.auth_token is configured. Enforced on
    every state-changing request (+ every read when protect_reads); accepts
    `Authorization: Bearer <token>` or the /login session cookie. A browser
    asking for a page without either is sent to /login; anything else gets
    a 401."""

    def __init__(self, app, token: str, protect_reads: bool = False):
        self.app, self.token, self.protect_reads = app, token, protect_reads
        self._bearer = b"Bearer " + token.encode()
        self._session = session_value(token).encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and self._needs_auth(scope):
            headers = dict(scope.get("headers") or [])
            if not self._authorised(headers):
                await self._refusal(scope, headers)(scope, receive, send)
                return
        await self.app(scope, receive, send)

    def _authorised(self, headers: dict) -> bool:
        # Compare raw bytes, never str: a malformed (non-UTF-8)
        # Authorization header must yield a clean 401, never a 500. A
        # str path can't do this safely — .decode() raises
        # UnicodeDecodeError on bad bytes, and even .decode(errors=...)
        # then feeds a non-ASCII str to hmac.compare_digest, which
        # rejects non-ASCII str with a TypeError. compare_digest handles
        # arbitrary bytes with no such restriction, in constant time.
        bearer = hmac.compare_digest(headers.get(b"authorization") or b"", self._bearer)
        cookie = hmac.compare_digest(_cookie(headers, SESSION_COOKIE.encode()), self._session)
        return bearer or cookie

    @staticmethod
    def _refusal(scope, headers: dict):
        accept = headers.get(b"accept") or b""
        if (scope.get("method") in ("GET", "HEAD") and b"text/html" in accept
                and b"hx-request" not in headers):
            target = scope.get("path", "/")
            if scope.get("query_string"):
                target += "?" + scope["query_string"].decode("latin-1")
            return RedirectResponse("/login?" + urlencode({"next": target}), status_code=303)
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    def _needs_auth(self, scope) -> bool:
        path = scope.get("path", "")
        if path in OPEN_PATHS or path.startswith(OPEN_PREFIXES):
            return False
        if scope.get("method") in STATE_CHANGING:
            return True
        return self.protect_reads
