from collections.abc import Mapping, Set
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.analytics.contracts import MetricsProvider
from aelev_media_engine.analytics.jobs import METRICS_COLLECTION_KIND, enqueue_due_metrics
from aelev_media_engine.editorial.development_news import (
    DEVELOPMENT_NEWS_KIND,
    RESELECT_NEWS_KIND,
    enqueue_next_development_proposal,
)
from aelev_media_engine.editorial.external_ranking import RANKING_KIND
from aelev_media_engine.editorial.selection import SELECTION_KIND, enqueue_due_selection
from aelev_media_engine.editorial.translation_jobs import TRANSLATION_KIND
from aelev_media_engine.editorial_bot.digest import (
    DIGEST_KIND,
    DigestSettings,
    enqueue_due_editorial_digest,
)
from aelev_media_engine.operations.backup_job import BACKUP_JOB_KIND, enqueue_daily_backup
from aelev_media_engine.publication.automatic_schedule import enqueue_due_automatic_deliveries
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryAdapter
from aelev_media_engine.publication.automatic_worker import AUTOMATIC_DELIVERY_KIND
from aelev_media_engine.publication.external_planning import assign_external_slots
from aelev_media_engine.publication.own_release import prepare_due_own_releases
from aelev_media_engine.source_polling import enqueue_due_polls
from aelev_media_engine.worker import JobHandler, ScheduleDue

# Массовый повторный отбор не должен занимать порцию до опроса источников.
BACKGROUND_KINDS = frozenset((METRICS_COLLECTION_KIND, BACKUP_JOB_KIND, RESELECT_NEWS_KIND))


def schedule_for(
    handlers: Mapping[str, JobHandler],
    *,
    automatic_adapter_keys: Set[str] = frozenset(),
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
    metrics_providers: Mapping[str, MetricsProvider] | None = None,
) -> ScheduleDue:
    news_configured = DEVELOPMENT_NEWS_KIND in handlers
    selection_configured = SELECTION_KIND in handlers
    digest = DigestSettings.from_environment() if DIGEST_KIND in handlers else None

    async def schedule(session: AsyncSession, now: datetime, limit: int) -> None:
        if news_configured:
            await enqueue_next_development_proposal(session)
        await enqueue_due_polls(session, now, limit)
        if selection_configured:
            await enqueue_due_selection(session, now, limit)
        if digest is not None:
            await enqueue_due_editorial_digest(session, now, limit, settings=digest)
        if TRANSLATION_KIND in handlers or AUTOMATIC_DELIVERY_KIND in handlers:
            await prepare_due_own_releases(
                session,
                now,
                limit,
                automatic_adapter_keys=automatic_adapter_keys,
                automatic_adapters=automatic_adapters,
            )
        if automatic_adapter_keys and AUTOMATIC_DELIVERY_KIND in handlers:
            if RANKING_KIND in handlers:
                await assign_external_slots(
                    session, now, limit, adapter_keys=automatic_adapter_keys
                )
            await enqueue_due_automatic_deliveries(
                session,
                now,
                limit,
                adapter_keys=automatic_adapter_keys,
                ranked_external=RANKING_KIND in handlers,
                automatic_adapters=automatic_adapters,
            )
        if BACKUP_JOB_KIND in handlers:
            await enqueue_daily_backup(session, now)
        if metrics_providers is not None and METRICS_COLLECTION_KIND in handlers:
            await enqueue_due_metrics(session, now, limit, providers=metrics_providers)

    return schedule
