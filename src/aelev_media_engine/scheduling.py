from collections.abc import Mapping
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.development_news import (
    DEVELOPMENT_NEWS_KIND,
    enqueue_next_development_proposal,
)
from aelev_media_engine.editorial.selection import SELECTION_KIND, enqueue_due_selection
from aelev_media_engine.publication.automatic_schedule import enqueue_due_automatic_deliveries
from aelev_media_engine.publication.automatic_worker import AUTOMATIC_DELIVERY_KIND
from aelev_media_engine.source_polling import enqueue_due_polls
from aelev_media_engine.worker import JobHandler, ScheduleDue


def schedule_for(
    handlers: Mapping[str, JobHandler], *, automatic_adapter_keys: frozenset[str] = frozenset()
) -> ScheduleDue:
    news_configured = DEVELOPMENT_NEWS_KIND in handlers
    selection_configured = SELECTION_KIND in handlers
    automatic_configured = AUTOMATIC_DELIVERY_KIND in handlers and bool(automatic_adapter_keys)
    if not news_configured and not selection_configured and not automatic_configured:
        return enqueue_due_polls

    async def schedule(session: AsyncSession, now: datetime, limit: int) -> None:
        if news_configured:
            await enqueue_next_development_proposal(session)
        await enqueue_due_polls(session, now, limit)
        if selection_configured:
            await enqueue_due_selection(session, now, limit)
        if automatic_configured:
            await enqueue_due_automatic_deliveries(
                session, now, limit, adapter_keys=automatic_adapter_keys
            )

    return schedule
