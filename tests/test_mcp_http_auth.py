"""
Tests for the streamable-HTTP transport's bearer-token middleware (MCP-6).

Uses Starlette's TestClient — no real network required.
"""

import pytest
from starlette.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route


@pytest.fixture
def base_app():
    """A minimal Starlette app with one route — used to verify middleware
    independently of FastMCP's streamable_http wiring (which has its own
    session requirements)."""
    async def ok(request):
        return PlainTextResponse("ok")

    return Starlette(routes=[Route("/mcp", ok, methods=["GET", "POST"])])


class TestBearerMiddleware:
    def test_missing_token_rejected(self, base_app):
        from mcp_server.server import _wrap_with_auth
        app = _wrap_with_auth(base_app, "bearer", "s3cret")
        client = TestClient(app)
        r = client.get("/mcp")
        assert r.status_code == 401
        assert "invalid_token" in r.text

    def test_wrong_token_rejected(self, base_app):
        from mcp_server.server import _wrap_with_auth
        app = _wrap_with_auth(base_app, "bearer", "s3cret")
        client = TestClient(app)
        r = client.get("/mcp", headers={"Authorization": "Bearer wrong"})
        assert r.status_code == 401

    def test_correct_token_passes(self, base_app):
        from mcp_server.server import _wrap_with_auth
        app = _wrap_with_auth(base_app, "bearer", "s3cret")
        client = TestClient(app)
        r = client.get("/mcp", headers={"Authorization": "Bearer s3cret"})
        assert r.status_code == 200
        assert r.text == "ok"

    def test_case_insensitive_bearer_token(self, base_app):
        from mcp_server.server import _wrap_with_auth
        app = _wrap_with_auth(base_app, "bearer", "s3cret")
        client = TestClient(app)
        r = client.get("/mcp", headers={"Authorization": "bearer s3cret"})
        assert r.status_code == 200

    def test_none_mode_passes_without_token(self, base_app):
        from mcp_server.server import _wrap_with_auth
        wrapped = _wrap_with_auth(base_app, "none", None)
        # `none` mode returns the app unchanged — auth is a no-op.
        client = TestClient(wrapped)
        r = client.get("/mcp")
        assert r.status_code == 200

    def test_bearer_without_secret_raises(self, base_app):
        from mcp_server.server import _wrap_with_auth
        with pytest.raises(ValueError, match="non-empty auth_token"):
            _wrap_with_auth(base_app, "bearer", "")

    def test_unknown_mode_raises(self, base_app):
        from mcp_server.server import _wrap_with_auth
        with pytest.raises(ValueError, match="unsupported mcp.http.auth"):
            _wrap_with_auth(base_app, "basic", "x")

    def test_malformed_bearer_header_rejected(self, base_app):
        from mcp_server.server import _wrap_with_auth
        app = _wrap_with_auth(base_app, "bearer", "s3cret")
        client = TestClient(app)
        # Missing "Bearer " prefix
        r = client.get("/mcp", headers={"Authorization": "s3cret"})
        assert r.status_code == 401
        # Three tokens
        r = client.get("/mcp", headers={"Authorization": "Bearer extra s3cret"})
        assert r.status_code == 401


class TestInsecureBindingWarning:
    def test_loopback_with_none_no_warning(self, caplog):
        from mcp_server.server import _warn_if_insecure_binding
        import logging
        caplog.set_level(logging.WARNING)
        _warn_if_insecure_binding("127.0.0.1", "none")
        assert not any("auth=none" in r.message for r in caplog.records)

    def test_public_bind_with_none_warns(self, caplog):
        from mcp_server.server import _warn_if_insecure_binding
        import logging
        caplog.set_level(logging.WARNING)
        _warn_if_insecure_binding("0.0.0.0", "none")
        assert any("auth=none" in r.message for r in caplog.records)


class TestUnsetTokenPlaceholder:
    """config/settings.yaml ships `auth_token: "${SEEQL_MCP_TOKEN}"` and the
    loader keeps an unresolved placeholder as the literal string. With the
    env var unset, bearer auth used to accept `Bearer ${SEEQL_MCP_TOKEN}`
    as the token. The placeholder now means "unset" (as api.auth does), and
    the HTTP transport refuses to start without a real token unless it is
    bound to loopback."""

    PLACEHOLDER = "${SEEQL_MCP_TOKEN}"

    def test_placeholder_is_not_a_token_off_loopback(self, base_app):
        from mcp_server.server import _wrap_with_auth
        with pytest.raises(ValueError, match="SEEQL_MCP_TOKEN"):
            _wrap_with_auth(base_app, "bearer", self.PLACEHOLDER, host="0.0.0.0")

    @pytest.mark.parametrize("token", [None, "", 12345])
    def test_unset_or_non_string_token_refused_off_loopback(self, base_app, token):
        from mcp_server.server import _wrap_with_auth
        with pytest.raises(ValueError):
            _wrap_with_auth(base_app, "bearer", token, host="10.0.0.5")

    def test_unknown_host_is_treated_as_non_loopback(self, base_app):
        from mcp_server.server import _wrap_with_auth
        with pytest.raises(ValueError):
            _wrap_with_auth(base_app, "bearer", self.PLACEHOLDER)

    def test_loopback_without_token_starts_and_warns(self, base_app, caplog):
        import logging
        from mcp_server.server import _wrap_with_auth
        caplog.set_level(logging.WARNING)
        app = _wrap_with_auth(base_app, "bearer", self.PLACEHOLDER, host="127.0.0.1")
        assert any("no auth token" in r.message.lower() for r in caplog.records)
        assert TestClient(app).get("/mcp").status_code == 200

    def test_real_token_still_enforced(self, base_app):
        from mcp_server.server import _wrap_with_auth
        app = _wrap_with_auth(base_app, "bearer", "s3cret", host="0.0.0.0")
        client = TestClient(app)
        assert client.get("/mcp", headers={"Authorization": f"Bearer {self.PLACEHOLDER}"}).status_code == 401
        assert client.get("/mcp", headers={"Authorization": "Bearer s3cret"}).status_code == 200

    def test_run_http_refuses_to_serve_with_placeholder_off_loopback(self, monkeypatch, tmp_path):
        """Through run_http, as `seeql mcp --http --bind 0.0.0.0` calls it with
        the config's unresolved placeholder. Only the uvicorn boundary is
        stubbed."""
        import config as config_module
        import mcp_server.server as srv
        config_module._config = {
            "monitoring_db": {"path": str(tmp_path / "m.db"), "wal_mode": False},
            "mcp": {"http": {"auth": "bearer", "auth_token": self.PLACEHOLDER}},
        }
        served = []
        monkeypatch.setattr(srv, "_serve_starlette", lambda app, host, port: served.append(app))
        with pytest.raises(ValueError, match="SEEQL_MCP_TOKEN"):
            srv.run_http(host="0.0.0.0", port=1, auth="bearer", auth_token=self.PLACEHOLDER)
        assert served == []

    def test_run_http_reads_placeholder_from_config_as_unset(self, monkeypatch, tmp_path):
        import config as config_module
        import mcp_server.server as srv
        config_module._config = {
            "monitoring_db": {"path": str(tmp_path / "m.db"), "wal_mode": False},
            "mcp": {"http": {"auth": "bearer", "auth_token": self.PLACEHOLDER}},
        }
        served = []
        monkeypatch.setattr(srv, "_serve_starlette", lambda app, host, port: served.append(app))
        with pytest.raises(ValueError):
            srv.run_http(host="192.168.1.10", port=1)
        assert served == []
