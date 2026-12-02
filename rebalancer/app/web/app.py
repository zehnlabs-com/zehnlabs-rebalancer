"""FastAPI construction, security headers, and application lifespan."""

from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Optional, Protocol

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ..application import RebalancerApplication
from ..presentation import (
    format_action_source,
    format_action_status,
    format_dashboard_time,
    format_eastern_time,
    format_strategy_name,
)
from .auth import AuthenticationService
from .routes import build_router

_WEB_ROOT = Path(__file__).resolve().parent
_DASHBOARD_CSS = _WEB_ROOT / "static" / "dashboard.css"
_FRAGMENT_POLL_JS = _WEB_ROOT / "static" / "fragment_poll.js"

_CSP = (
    "default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; "
    "object-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'"
)


class ApplicationLifecycle(Protocol):
    async def start(self) -> None: ...

    async def stop(self) -> None: ...


def create_web_app(
    application: RebalancerApplication,
    auth: AuthenticationService,
    *,
    lifecycle: Optional[ApplicationLifecycle] = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if lifecycle is not None:
            await lifecycle.start()
        try:
            yield
        finally:
            if lifecycle is not None:
                await lifecycle.stop()

    app = FastAPI(
        title="Zehnlabs Rebalancer",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    templates = Jinja2Templates(directory=str(_WEB_ROOT / "templates"))
    templates.env.filters["eastern_time"] = format_eastern_time
    templates.env.filters["dashboard_time"] = format_dashboard_time
    templates.env.filters["action_source"] = format_action_source
    templates.env.filters["action_status"] = format_action_status
    templates.env.filters["strategy_name"] = getattr(
        application, "strategy_display_name", format_strategy_name
    )
    templates.env.globals["dashboard_css_version"] = hashlib.sha256(
        _DASHBOARD_CSS.read_bytes()
    ).hexdigest()
    templates.env.globals["fragment_poll_js_version"] = hashlib.sha256(
        _FRAGMENT_POLL_JS.read_bytes()
    ).hexdigest()
    app.mount("/static", StaticFiles(directory=str(_WEB_ROOT / "static")), name="static")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        if request.url.path != "/healthz" and not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        content_type = response.headers.get("content-type", "")
        if "text/html" in content_type:
            response.headers["Content-Security-Policy"] = _CSP
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "same-origin"
            response.headers["Permissions-Policy"] = (
                "accelerometer=(), camera=(), geolocation=(), microphone=(), payment=(), usb=()"
            )
            response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> JSONResponse:
        try:
            healthy = application.state.health_check()
        except Exception:
            healthy = False
        return JSONResponse(
            {"status": "ok" if healthy else "unavailable"},
            status_code=200 if healthy else 503,
        )

    @app.exception_handler(Exception)
    async def safe_error(_request: Request, _exc: Exception) -> HTMLResponse:
        return HTMLResponse(
            "<!doctype html><title>Request failed</title>"
            "<h1>Request could not be completed</h1>"
            "<p>Try again or inspect the service logs.</p>",
            status_code=500,
        )

    app.include_router(build_router(application, auth, templates))
    return app
