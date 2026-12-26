"""Cross-site requests are refused, and protect_reads covers the browser pages.

1. With no api.auth_token (the default) every POST was open, so any web page a
   user of the dashboard visited could make their browser POST to
   /api/v1/agent/analyze, /collect/* or /api/v1/alerts/test. Every
   state-changing request now has to come from the dashboard's own origin when
   the browser says where it comes from (Origin, else Referer). A client that
   sends neither header (curl, scripts, scrapers) is not a browser page and
   is let through, as before.

2. api.protect_reads only covered /api/v1, so the dashboard and /data/* stayed
   readable without the token. It now covers every page but the probes; a
   browser signs in once at /login (form or ?token=), which sets an HttpOnly,
   SameSite=Strict cookie the middleware accepts like the bearer header.
"""

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import config as config_module
from storage.connection import reset_connections

SCHEMA_SQL_PATH = Path(__file__).parent.parent / "storage" / "schema.sql"
TOKEN = "s3cret-test-token"
SELF = "http://testserver"          # TestClient's origin
EVIL = "https://evil.example"
# A POST route that does nothing: reaching it gives 404/405, refusing gives
# 401/403, so no test runs a collection, an LLM call or an alert.
NOOP = "/api/v1/no-such-endpoint"


@pytest.fixture
def make_client(tmp_path, test_config):
    def _make(api_cfg=None):
        cfg = dict(test_config)
        cfg["monitoring_db"] = dict(cfg["monitoring_db"])
        db_path = tmp_path / "auth.db"
        cfg["monitoring_db"]["path"] = str(db_path)
        if api_cfg is not None:
            cfg["api"] = api_cfg
        conn = sqlite3.connect(str(db_path))
        conn.executescript(SCHEMA_SQL_PATH.read_text())
        conn.close()
        config_module._config = cfg
        from api.app import create_app
        return TestClient(create_app(), follow_redirects=False)

    yield _make
    reset_connections()


def _reached(resp):
    return resp.status_code in (404, 405)


# -- 1. same-origin check -----------------------------------------------------

@pytest.mark.parametrize("api_cfg", [None, {"auth_token": TOKEN}], ids=["no-token", "token"])
class TestSameOrigin:
    def _post(self, client, path=NOOP, method="POST", **headers):
        if client.app_state_token:
            headers.setdefault("Authorization", f"Bearer {TOKEN}")
        return client.request(method, path, headers=headers)

    @pytest.fixture
    def client(self, make_client, api_cfg):
        c = make_client(api_cfg)
        c.app_state_token = bool(api_cfg)
        return c

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_cross_site_origin_refused(self, client, method):
        resp = self._post(client, method=method, Origin=EVIL)
        assert resp.status_code == 403
        assert "origin" in resp.json()["error"]

    def test_cross_site_referer_refused(self, client):
        assert self._post(client, Referer=f"{EVIL}/page").status_code == 403

    def test_origin_wins_over_referer(self, client):
        assert self._post(client, Origin=EVIL, Referer=f"{SELF}/dashboard").status_code == 403

    @pytest.mark.parametrize("origin", ["null", "http://testserver:8081", "http://testserver:443",
                                        "http://testserver.evil.example", "not a url"])
    def test_lookalike_origins_refused(self, client, origin):
        assert self._post(client, Origin=origin).status_code == 403

    def test_scheme_is_not_compared(self, client):
        """Behind a TLS-terminating proxy the page is https and the app is
        reached over http; the host is what identifies the site."""
        assert _reached(self._post(client, Origin="https://testserver"))

    def test_same_origin_allowed(self, client):
        assert _reached(self._post(client, Origin=SELF))
        assert _reached(self._post(client, Origin="HTTP://TestServer:80"))
        assert _reached(self._post(client, Referer=f"{SELF}/dashboard/todo?server=a"))

    def test_no_origin_or_referer_allowed(self, client):
        """curl and scripts send neither header."""
        assert _reached(self._post(client))

    def test_proxy_forwarded_host_allowed(self, client):
        """Behind a proxy that rewrites Host, the browser's origin is the
        proxy's public host, which the proxy passes as X-Forwarded-Host."""
        resp = self._post(client, Origin="https://seeql.example.org",
                          Host="127.0.0.1:8080", **{"X-Forwarded-Host": "seeql.example.org"})
        assert _reached(resp)

    def test_reads_are_not_checked(self, client):
        resp = client.get("/health", headers={"Origin": EVIL})
        assert resp.status_code == 200

    def test_webhooks_keep_their_own_auth(self, client):
        resp = client.post("/webhooks/nope", headers={"Origin": EVIL})
        assert resp.status_code != 403


def test_real_endpoints_refuse_cross_site_posts(make_client):
    client = make_client(None)
    # Nothing behind these routes may run: no MySQL, no LLM, no alert.
    with patch("agent.llm_agent.run_analysis", autospec=True) as analyze, \
            patch("storage.connection.get_prod_connection", autospec=True) as mysql, \
            patch("alerting.engine._build_channels", autospec=True) as channels:
        for path in ("/api/v1/agent/analyze", "/collect/fast", "/collect/all",
                     "/api/v1/alerts/test"):
            assert client.post(path, headers={"Origin": EVIL}).status_code == 403, path
    assert not (analyze.called or mysql.called or channels.called)


def test_trusted_origins_config(make_client):
    client = make_client({"trusted_origins": ["https://seeql.example.org"]})
    assert _reached(client.post(NOOP, headers={"Origin": "https://seeql.example.org"}))
    assert client.post(NOOP, headers={"Origin": EVIL}).status_code == 403


# -- 2. protect_reads covers every page; browser login ------------------------

@pytest.fixture
def locked(make_client):
    return make_client({"auth_token": TOKEN, "protect_reads": True})


HTML = {"Accept": "text/html,application/xhtml+xml"}


@pytest.mark.parametrize("path", ["/", "/dashboard", "/dashboard/queries?range=7d",
                                  "/dashboard/todo", "/docs"])
def test_pages_send_a_browser_to_login(locked, path):
    resp = locked.get(path, headers=HTML)
    assert resp.status_code == 303
    from urllib.parse import parse_qs, urlsplit
    loc = urlsplit(resp.headers["location"])
    assert loc.path == "/login"
    assert parse_qs(loc.query)["next"] == [path]


@pytest.mark.parametrize("path", ["/dashboard/partials/health-bar", "/data/queries",
                                  "/data/locks", "/status", "/api/v1/incidents/recent",
                                  "/openapi.json"])
def test_reads_need_the_token(locked, path):
    assert locked.get(path).status_code == 401


@pytest.mark.parametrize("path", ["/health", "/metrics", "/static/js/charts.js", "/login"])
def test_probes_static_and_login_stay_open(locked, path):
    assert locked.get(path).status_code == 200


def test_bearer_header_reads_pages(locked):
    auth = {"Authorization": f"Bearer {TOKEN}"}
    assert locked.get("/dashboard", headers=auth).status_code == 200
    assert locked.get("/data/queries", headers=auth).status_code == 200


def _login(client, token=TOKEN, next_="/dashboard/queries"):
    return client.post("/login", data={"token": token, "next": next_},
                       headers={"Origin": SELF})


def test_login_form_sets_a_strict_http_only_cookie(locked):
    page = locked.get("/login?next=/dashboard/todo")
    assert '<form method="post" action="/login"' in page.text
    assert 'value="/dashboard/todo"' in page.text

    resp = _login(locked)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/dashboard/queries"
    cookie = resp.headers["set-cookie"]
    assert cookie.startswith("seeql_session=")
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie.replace("Strict", "strict")
    assert "Path=/" in cookie
    assert TOKEN not in cookie              # the cookie is derived, not the token

    for path in ("/dashboard", "/dashboard/partials/health-bar", "/data/queries",
                 "/api/v1/incidents/recent"):
        assert locked.get(path).status_code == 200, path


def test_login_page_skips_the_form_for_a_signed_in_browser(locked):
    """A link from another site (a chat message) arrives without the
    SameSite=Strict cookie, and so does the redirect to /login. The sign-in
    page reloads itself once (same-site now, so the cookie is sent) before
    asking for the token."""
    first = locked.get("/login?next=/dashboard/todo")
    assert '<meta http-equiv="refresh" content="0;url=/login?next=%2Fdashboard%2Ftodo&amp;check=1">' \
        in first.text
    assert "http-equiv" not in locked.get("/login?next=/dashboard/todo&check=1").text
    _login(locked)
    resp = locked.get("/login?next=/dashboard/todo&check=1")
    assert resp.status_code == 303 and resp.headers["location"] == "/dashboard/todo"


def test_wrong_token_does_not_log_in(locked):
    resp = _login(locked, token="wrong")
    assert resp.status_code == 401
    assert "set-cookie" not in resp.headers
    assert locked.get("/data/queries").status_code == 401


def test_query_token_logs_in_and_drops_the_token_from_the_url(locked):
    resp = locked.get(f"/login?token={TOKEN}&next=/dashboard/locks")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/dashboard/locks"
    assert "seeql_session=" in resp.headers["set-cookie"]
    assert locked.get("/dashboard/locks").status_code == 200


@pytest.mark.parametrize("next_", ["//evil.example/x", "https://evil.example/", "/\\evil.example",
                                   "javascript:alert(1)", ""])
def test_login_only_redirects_within_the_site(locked, next_):
    resp = _login(locked, next_=next_)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/dashboard"


def test_forged_cookie_refused(locked):
    locked.cookies.set("seeql_session", TOKEN)
    assert locked.get("/data/queries").status_code == 401
    locked.cookies.set("seeql_session", "0" * 64)
    assert locked.get("/data/queries").status_code == 401


def test_cookie_lets_the_dashboard_post_same_origin_only(locked):
    _login(locked)
    assert _reached(locked.post(NOOP, headers={"Origin": SELF}))
    assert locked.post(NOOP, headers={"Origin": EVIL}).status_code == 403


def test_cookie_also_authorises_posts_without_protect_reads(make_client):
    client = make_client({"auth_token": TOKEN, "protect_reads": False})
    assert client.post(NOOP).status_code == 401
    _login(client)
    assert _reached(client.post(NOOP, headers={"Origin": SELF}))


def test_defaults_unchanged(make_client):
    """No token, or protect_reads off: every read stays open, no login."""
    for cfg in (None, {"protect_reads": True}, {"auth_token": TOKEN, "protect_reads": False}):
        client = make_client(cfg)
        for path in ("/dashboard", "/data/queries", "/api/v1/incidents/recent"):
            assert client.get(path, headers=HTML).status_code == 200, (cfg, path)


def test_login_without_a_token_configured_goes_to_the_dashboard(make_client):
    client = make_client(None)
    resp = client.get("/login")
    assert resp.status_code == 303 and resp.headers["location"] == "/dashboard"
    resp = _login(client, token="anything")
    assert resp.status_code == 303 and "set-cookie" not in resp.headers
