from collections.abc import Mapping
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.development_news import (
    DEVELOPMENT_NEWS_KIND,
    enqueue_next_development_proposal,
)
from aelev_media_engine.source_polling import enqueue_due_polls
from aelev_media_engine.worker import JobHandler, ScheduleDue


def schedule_for(handlers: Mapping[str, JobHandler]) -> ScheduleDue:
    if DEVELOPMENT_NEWS_KIND not in handlers:
        return enqueue_due_polls

    async def schedule(session: AsyncSession, now: datetime, limit: int) -> None:
        await enqueue_next_development_proposal(session)
        await enqueue_due_polls(session, now, limit)

    return schedule
