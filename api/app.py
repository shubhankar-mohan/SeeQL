"""FastAPI application factory for SeeQL."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from api.auth import BearerTokenMiddleware, SameOriginMiddleware, resolve_auth_token
from api.routes import router
from api.dashboard_routes import router as dashboard_router
from api.dashboard_api import router as dashboard_api_router
from config import get_config

BASE_DIR = Path(__file__).resolve().parent.parent


def create_app() -> FastAPI:
    app = FastAPI(
        title="SeeQL",
        description="MySQL DBA Agent - LLM-powered MySQL monitoring",
        version="0.1.0",
    )

    # Optional token auth (api.auth_token) — inert until configured, so
    # existing deployments/tests that never set a token are unaffected.
    api_cfg = get_config().get("api") or {}
    auth_token = resolve_auth_token(api_cfg)
    app.state.auth_token = auth_token
    if auth_token:
        app.add_middleware(
            BearerTokenMiddleware,
            token=auth_token,
            protect_reads=bool(api_cfg.get("protect_reads", False)),
        )
    # Always on, and outermost: a browser page on another site cannot make
    # a dashboard user's browser POST here, token or not (api/auth.py).
    app.add_middleware(SameOriginMiddleware,
                       trusted_origins=api_cfg.get("trusted_origins") or ())

    # Static files
    static_dir = BASE_DIR / "static"
    static_dir.mkdir(exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # Jinja2 templates
    templates_dir = BASE_DIR / "templates"
    templates = Jinja2Templates(directory=str(templates_dir))
    # Statement text is shown with its literals masked (api/sql_display.py).
    from api.sql_display import display_sql, show_sql_literals
    templates.env.filters["sql"] = display_sql
    templates.env.globals["show_sql_literals"] = show_sql_literals
    app.state.templates = templates

    # Core routers
    from api.login_routes import router as login_router
    app.include_router(login_router)
    app.include_router(router)
    app.include_router(dashboard_router)
    app.include_router(dashboard_api_router)

    # Prometheus metrics endpoint
    try:
        from api.prometheus import router as prom_router
        app.include_router(prom_router)
    except ImportError:
        pass  # prometheus_client not installed

    # Agent API routes
    from api.agent_routes import router as agent_router
    app.include_router(agent_router)

    # Inbound webhook receiver (CP6)
    from api.webhook_routes import router as webhook_router
    app.include_router(webhook_router)

    # Bare domain -> dashboard, so the root URL works without an nginx redirect.
    @app.get("/", include_in_schema=False)
    def _root_to_dashboard():
        return RedirectResponse(url="/dashboard")

    return app


# Module-level instance for uvicorn (uvicorn api.app:app)
app = create_app()
