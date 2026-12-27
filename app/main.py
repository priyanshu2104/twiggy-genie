"""FastAPI application entrypoint, serving REST (/api/*), MCP (/mcp), and Genie UI (/)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.routing import Route

from app.agent.graph import SessionStore
from app.api.chat_routes import chat_router
from app.api.deps import get_now
from app.api.routes import router as api_router
from app.config import Settings, get_settings
from app.db import dispose_engine, get_session, get_sessionmaker, init_engine
from app.domain.errors import AppError
from app.mcp_server.server import (
    BearerAuthMCPApp,
    build_transport_security,
    create_mcp_server,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(
    *,
    settings: Settings | None = None,
    session_factory_provider: Callable[[], async_sessionmaker[AsyncSession]] | None = None,
    clock_provider: Callable[[], datetime] | None = None,
    manage_engine_lifecycle: bool = True,
    llm_override: Any = None,
) -> FastAPI:
    cfg = settings or get_settings()
    sf_provider = session_factory_provider or get_sessionmaker
    clk_provider = clock_provider or (lambda: datetime.now(timezone.utc))

    mcp_server = create_mcp_server(
        settings=cfg,
        session_factory_provider=sf_provider,
        clock_provider=clk_provider,
    )
    mcp_starlette = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=build_transport_security(cfg),
    )
    mcp_asgi = BearerAuthMCPApp(
        mcp_starlette,
        session_factory_provider=sf_provider,
        clock_provider=clk_provider,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if manage_engine_lifecycle:
            init_engine(cfg.database_url)
        try:
            async with mcp_server.session_manager.run():
                yield
        finally:
            if manage_engine_lifecycle:
                await dispose_engine()

    app = FastAPI(title="Twiggy Genie", version="0.5.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.session_store = SessionStore()
    app.state.session_factory_provider = sf_provider
    app.state.clock_provider = clk_provider
    app.state.llm_override = llm_override

    if session_factory_provider is not None:
        async def _override_session():
            async with sf_provider()() as s:
                yield s
        app.dependency_overrides[get_session] = _override_session

    if clock_provider is not None:
        app.dependency_overrides[get_now] = clk_provider

    @app.exception_handler(AppError)
    async def _app_error_handler(_request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        )

    @app.api_route("/health", methods=["GET", "HEAD"])
    async def health() -> dict[str, str]:
        async with sf_provider()() as session:
            await session.execute(text("SELECT 1"))
        return {"status": "ok"}

    app.include_router(api_router)
    app.include_router(chat_router)
    # Attach /mcp directly as an ASGI route so POST /mcp never triggers a 307 trailing-slash redirect.
    app.router.routes.append(Route("/mcp", endpoint=mcp_asgi, methods=["GET", "POST", "DELETE"]))

    # Serve built React + Vite frontend when present (built into app/static).
    if STATIC_DIR.is_dir():
        assets_dir = STATIC_DIR / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        async def _spa_fallback(full_path: str):
            candidate = STATIC_DIR / full_path
            if full_path and candidate.is_file() and STATIC_DIR in candidate.resolve().parents:
                return FileResponse(candidate)
            index = STATIC_DIR / "index.html"
            if index.is_file():
                return FileResponse(index)
            return JSONResponse({"error": {"code": "NOT_FOUND", "message": "Not found"}}, status_code=404)

    return app


app = create_app()
