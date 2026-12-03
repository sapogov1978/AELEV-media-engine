from collections.abc import Mapping
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.development_news import (
    DEVELOPMENT_NEWS_KIND,
    enqueue_next_development_proposal,
)
from aelev_media_engine.editorial.selection import SELECTION_KIND, enqueue_due_selection
from aelev_media_engine.source_polling import enqueue_due_polls
from aelev_media_engine.worker import JobHandler, ScheduleDue


def schedule_for(handlers: Mapping[str, JobHandler]) -> ScheduleDue:
    news_configured = DEVELOPMENT_NEWS_KIND in handlers
    selection_configured = SELECTION_KIND in handlers
    if not news_configured and not selection_configured:
        return enqueue_due_polls

    async def schedule(session: AsyncSession, now: datetime, limit: int) -> None:
        if news_configured:
            await enqueue_next_development_proposal(session)
        await enqueue_due_polls(session, now, limit)
        if selection_configured:
            await enqueue_due_selection(session, now, limit)

    return schedule
