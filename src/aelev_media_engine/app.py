import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine
from aelev_media_engine.job_models import Job, JobAttempt


def create_app(settings: Settings | None = None) -> FastAPI:
    configured = settings or Settings.from_environment()
    engine = create_engine(configured)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(title="AELEV Media Engine", lifespan=lifespan)

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readiness() -> JSONResponse:
        try:
            async with (
                asyncio.timeout(configured.readiness_timeout_seconds),
                engine.connect() as connection,
            ):
                await connection.execute(select(Job).limit(0))
                await connection.execute(select(JobAttempt).limit(0))
        except (SQLAlchemyError, TimeoutError):
            return JSONResponse({"status": "not_ready"}, status_code=503)
        return JSONResponse({"status": "ready"})

    return app
