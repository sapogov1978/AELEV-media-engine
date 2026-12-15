"""Состояние чтения источника без содержимого записей и реквизитов подключения."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.job_models import Job, JobAttempt, JobState
from aelev_media_engine.source_adapters.runtime import source_adapters
from aelev_media_engine.sources.models import Source, SourceRevision
from aelev_media_engine.sources.schemas import SourceDiagnostics
from aelev_media_engine.sources.service import removed_revision


async def diagnose(session: AsyncSession, source: Source) -> SourceDiagnostics:
    adapter = source_adapters().get(source.adapter)
    pollable = adapter and (
        adapter.poll_id_prefix is None or source.external_id.startswith(adapter.poll_id_prefix)
    )
    poll = await session.get(Job, source.poll_job_id) if source.poll_job_id else None
    failure = None
    if poll and poll.attempts:
        failure = await session.scalar(
            select(JobAttempt.error_code).where(
                JobAttempt.job_id == poll.id, JobAttempt.number == poll.attempts
            )
        )
    revisions, prepared, latest = (
        await session.execute(
            select(
                func.count(),
                func.count(SourceRevision.prepared_at),
                func.max(SourceRevision.received_at),
            ).where(SourceRevision.source_id == source.id, ~removed_revision())
        )
    ).one()
    return SourceDiagnostics.model_validate(
        dict(
            version=source.policy_version,
            adapter=source.adapter,
            access=source.access,
            status=source.status,
            permissions=source.permissions,
            poll_interval_seconds=source.poll_interval_seconds,
            default_interval_seconds=adapter.poll_seconds if adapter and pollable else None,
            last_read_at=source.last_read_at,
            initial_completed_at=source.initial_completed_at,
            revisions=revisions,
            prepared=prepared,
            latest_at=latest,
            poll_state=poll.state if poll else None,
            retry_at=poll.available_at if poll and poll.state == JobState.QUEUED else None,
            error=failure,
        )
    )
