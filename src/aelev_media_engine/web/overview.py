from fastapi import APIRouter, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.publication import AudienceReaders
from aelev_media_engine.analytics.audience import AudienceOverview, audience_targets
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.queue_overview import queue_overview
from aelev_media_engine.security.api import BearerCredentials, require_api_session


def build_overview_router(
    sessions: async_sessionmaker[AsyncSession], readers: AudienceReaders
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/overview", tags=["overview"])
    audience = AudienceOverview(readers)

    @router.get("/queue", summary="Посмотреть очередь выпуска по источникам")
    async def queue(
        request: Request, response: Response, bearer: BearerCredentials
    ) -> dict[str, object]:
        async with sessions() as session:
            await require_api_session(session, request, bearer, now=utc_now(), mutation=False)
            response.headers["Cache-Control"] = "no-store"
            return await queue_overview(session)

    @router.get("/audience", summary="Посмотреть подписчиков по площадкам")
    async def subscribers(
        request: Request, response: Response, bearer: BearerCredentials
    ) -> dict[str, object]:
        async with sessions() as session:
            await require_api_session(session, request, bearer, now=utc_now(), mutation=False)
            targets = await audience_targets(session)
        response.headers["Cache-Control"] = "no-store"
        return await audience.read(targets)

    return router
