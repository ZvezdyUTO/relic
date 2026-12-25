"""FastAPI application factory assembling security middleware, static assets, and modular domain routers."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from relic.platforms.onebot.webui import NapCatWebUIClient
from relic.platforms.registry import PlatformRegistry
from relic.providers.openai_compat import test_api_connection
from relic.runtime.manager import BotManager
from relic.storage.registry_repo import RegistryRepo, env_first
from relic.web.deps import WebContext
from relic.web.routers import (
    build_assets_router,
    build_bots_router,
    build_corpus_router,
    build_observability_router,
    build_platform_ops_router,
    build_simulate_router,
    build_system_router,
)
from relic.web.security import install_security_middleware

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(
    reg: RegistryRepo,
    origin: str,
    *,
    api_tester: Callable[[str, str, str], Any] = test_api_connection,
    napcat_client: Any = None,
    platforms: PlatformRegistry | None = None,
    auto_connect: bool = True,
    admin_token: str = "",
) -> FastAPI:
    napcat = napcat_client or NapCatWebUIClient()
    if platforms is not None:
        reg._platforms = platforms
    manager = BotManager(reg, napcat, platforms=platforms, auto_connect=auto_connect)
    expected_host = urlsplit(origin).netloc
    token_required = (admin_token or env_first("RELIC_ADMIN_TOKEN", "TUNER_ADMIN_TOKEN")).strip()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> Any:
        try:
            await manager.start_background()
            yield
        finally:
            await manager.stop_all()

    app = FastAPI(
        title="Relic Console",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.registry = reg
    app.state.manager = manager
    app.state.napcat = napcat

    install_security_middleware(
        app,
        origin=origin,
        expected_host=expected_host,
        token_required=token_required,
    )

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/ui.js")
    async def legacy_ui_script() -> RedirectResponse:
        return RedirectResponse(url="/static/js/main.js", status_code=307)

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    ctx = WebContext(reg=reg, manager=manager, napcat=napcat, api_tester=api_tester)
    app.include_router(build_system_router(ctx))
    app.include_router(build_bots_router(ctx))
    app.include_router(build_platform_ops_router(ctx))
    app.include_router(build_corpus_router(ctx))
    app.include_router(build_assets_router(ctx))
    app.include_router(build_simulate_router(ctx))
    app.include_router(build_observability_router(ctx))
    return app
