from datetime import datetime, timedelta

from sqlalchemy import and_, case, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import as_utc, enqueue
from aelev_media_engine.source_adapters.runtime import DEFAULT_POLL_SECONDS, source_adapters
from aelev_media_engine.source_sync import SOURCE_REFRESH_KIND
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.schemas import SourceAccess, SourceStatus
from aelev_media_engine.sources.service import enable_external_analysis

_TERMINAL_STATES = (JobState.SUCCEEDED, JobState.DEAD_LETTER)


async def enqueue_due_polls(session: AsyncSession, now: datetime, limit: int) -> None:
    """Поставить просроченные опросы, сохранив связь с задачей в одной транзакции."""
    now = as_utc(now)
    previous = aliased(Job)
    adapters = source_adapters()
    if not adapters:
        return
    default_interval = case(
        {key: adapter.poll_seconds for key, adapter in adapters.items()},
        value=Source.adapter,
        else_=DEFAULT_POLL_SECONDS,
    )
    pollable = [
        and_(
            Source.adapter == key,
            Source.external_id.startswith(adapter.poll_id_prefix, autoescape=True),
        )
        if adapter.poll_id_prefix is not None
        else Source.adapter == key
        for key, adapter in adapters.items()
    ]
    interval = func.coalesce(Source.poll_interval_seconds, default_interval)
    last_activity = func.greatest(Source.last_read_at, previous.created_at)
    due_at = last_activity + interval * literal_column("INTERVAL '1 second'")
    sources = await session.scalars(
        select(Source)
        .outerjoin(previous, previous.id == Source.poll_job_id)
        .where(
            or_(*pollable),
            Source.status == SourceStatus.ACTIVE,
            Source.access == SourceAccess.PUBLIC,
            or_(due_at.is_(None), due_at <= now),
            or_(
                previous.id.is_(None),
                and_(previous.state.in_(_TERMINAL_STATES), previous.available_at <= now),
            ),
        )
        .order_by(due_at.asc().nulls_first(), Source.created_at, Source.id)
        .limit(limit)
        .with_for_update(of=Source, skip_locked=True)
        .execution_options(populate_existing=True)
    )
    for source in sources:
        # После блокировки проверяем задачу на свежем снимке READ COMMITTED.
        last_poll = await session.get(Job, source.poll_job_id) if source.poll_job_id else None
        if last_poll and (last_poll.state not in _TERMINAL_STATES or last_poll.available_at > now):
            continue
        timestamps = [source.last_read_at, last_poll.created_at if last_poll else None]
        observed_at = max((value for value in timestamps if value is not None), default=None)
        seconds = source.poll_interval_seconds or adapters[source.adapter].poll_seconds
        if observed_at is not None and observed_at + timedelta(seconds=seconds) > now:
            continue

        enable_external_analysis(
            session,
            source,
            now,
            cursor_is_content_hash=adapters[source.adapter].cursor_is_content_hash,
        )
        job = await enqueue(
            session,
            kind=SOURCE_REFRESH_KIND,
            idempotency_key=f"poll:{source.id}:{source.policy_version}:{source.poll_job_id}",
            payload={"source_id": str(source.id), "policy_version": source.policy_version},
            now=now,
        )
        source.poll_job_id = job.id
