"""FastAPI application factory (api process)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import text

from app.api_deps import SessionDep
from app.api_errors import error_response, install_error_handlers
from app.competitors.router import router as competitors_router
from app.core.logging import configure_logging
from app.core.settings import Settings, get_settings
from app.db.session import create_engine, create_sessionmaker
from app.snapshots.router import router as snapshots_router
from app.stats.router import router as stats_router


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(settings)
        app.state.engine = engine
        app.state.sessionmaker = create_sessionmaker(engine)
        yield
        await engine.dispose()

    app = FastAPI(title="CompetitorPulse", version="0.1.0", lifespan=lifespan)
    app.dependency_overrides[get_settings] = lambda: settings
    install_error_handlers(app)
    app.include_router(competitors_router)
    app.include_router(snapshots_router)
    app.include_router(stats_router)

    @app.get("/api/health", response_model=None)
    async def health(session: SessionDep) -> object:
        try:
            await asyncio.wait_for(session.execute(text("SELECT 1")), timeout=3)
        except Exception:  # the health endpoint must answer even when the DB is down
            return error_response(503, "internal", "Database unavailable.")
        return {"status": "ok"}

    return app


app = create_app()
