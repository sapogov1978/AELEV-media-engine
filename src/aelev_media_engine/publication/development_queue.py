from datetime import datetime
from uuid import UUID

from sqlalchemy import literal, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.development_news import DevelopmentProposal
from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.editorial.review import get_review
from aelev_media_engine.editorial.review_models import ReviewDecision
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.external_quota import editorial_day_bounds
from aelev_media_engine.publication.models import (
    DELIVERY_CONTROL_ID,
    DevelopmentRelease,
    PublicationDeliveryControl,
)
from aelev_media_engine.publication.registry import PublicationConflict, PublicationDeferred
from aelev_media_engine.security.access import Principal
from aelev_media_engine.sources.models import Source, SourceHistory, SourceRevision
from aelev_media_engine.sources.schemas import SourceOperation
from aelev_media_engine.sources.service import (
    active_development_sources,
    current_development_revisions,
    lock_development_selection,
)

DEFAULT_DEVELOPMENT_TAG = "AELEV-development"


async def lock_development_queue(session: AsyncSession, revision_id: UUID | None) -> list[Source]:
    """Блокировать состав источников и их состояние до блокировки отдельного черновика."""
    await lock_development_selection(session)
    # Предпросмотр требует блокировку на запись строки источника. Берём её в общем порядке.
    sources = await active_development_sources(session, write_lock=True)
    source_id = await session.scalar(
        select(SourceRevision.source_id).where(SourceRevision.id == revision_id)
    )
    if source_id not in {source.id for source in sources}:
        raise PublicationConflict("Источник новости отсутствует в очереди разработки")
    return sources


async def _require_earliest(
    session: AsyncSession,
    principal: Principal,
    sources: list[Source],
    revision: SourceRevision,
    published_at: datetime,
) -> None:
    order = tuple_(
        SourceRevision.published_at,
        SourceRevision.source_external_id,
        SourceRevision.external_id,
        SourceRevision.id,
    )
    requested = tuple_(
        literal(published_at),
        literal(revision.source_external_id),
        literal(revision.external_id),
        literal(revision.id),
    )
    operations = [SourceOperation.STORE.value, SourceOperation.MODEL.value]
    rows = await session.execute(
        current_development_revisions(sources)
        .with_only_columns(
            Draft.id,
            SourceRevision.id,
            SourceRevision.url,
            DevelopmentProposal.decision,
            Job.state,
            maintain_column_froms=True,
        )
        .outerjoin(
            Draft,
            (Draft.source_revision_id == SourceRevision.id)
            & (Draft.kind == MaterialKind.DEVELOPMENT),
        )
        .outerjoin(DevelopmentProposal, DevelopmentProposal.source_revision_id == SourceRevision.id)
        .outerjoin(Job, Job.id == DevelopmentProposal.job_id)
        .outerjoin(DevelopmentRelease, DevelopmentRelease.source_revision_id == SourceRevision.id)
        .where(
            SourceRevision.published_at.is_not(None),
            order < requested,
            DevelopmentRelease.source_revision_id.is_(None),
            Draft.id.is_not(None)
            | (
                (
                    DevelopmentProposal.decision.is_(None)
                    | DevelopmentProposal.decision.not_in(("technical_only", "unconfirmed_impact"))
                )
                & SourceRevision.text.is_not(None)
                & Source.permissions.contains(operations)
                & SourceHistory.settings["permissions"].contains(operations)
            ),
        )
    )
    for draft_id, source_revision_id, source_url, preparation, job_state in rows:
        if draft_id is not None:
            review = await get_review(session, principal, draft_id)
            decision = review.decision or review.original_decision
            if decision is not None and decision.decision is ReviewDecision.REJECTED:
                continue
        if draft_id is None and (job_state is JobState.DEAD_LETTER or preparation == "unavailable"):
            raise PublicationDeferred(
                "Автоматическая подготовка более ранней новости не завершилась. "
                f"Создайте черновик по записи {source_revision_id} через "
                "/api/v1/content/from-source. "
                f"Ченджлог {source_url}"
            )
        raise PublicationDeferred(
            "Сначала завершите разбор или начните выпуск более ранней новости. "
            f"Запись {source_revision_id} в ченджлоге {source_url}"
        )


async def reserve_development_release(
    session: AsyncSession, principal: Principal, draft: Draft, sources: list[Source]
) -> datetime:
    """Зарезервировать начало выпуска с уже удерживаемыми блокировками очереди и черновика."""
    if draft.source_revision_id is None:
        raise PublicationConflict("Для новости требуется датированная запись ченджлога")
    existing = await session.get(DevelopmentRelease, draft.source_revision_id)
    if existing is not None:
        if existing.draft_id != draft.id:
            raise PublicationConflict("Эта запись ченджлога уже вошла в другой выпуск")
        return utc_now()
    revision = await session.get(SourceRevision, draft.source_revision_id)
    if revision is None or revision.published_at is None:
        raise PublicationConflict("Для новости требуется датированная запись ченджлога")
    source = next((source for source in sources if source.id == revision.source_id), None)
    if source is None:
        raise PublicationConflict("Источник новости отсутствует в очереди разработки")
    if source.initial_completed_at is None:
        raise PublicationDeferred(
            "Дождитесь завершения первичного импорта репозитория этой новости"
        )
    now = utc_now()
    if revision.published_at > now:
        raise PublicationDeferred("Время события ченджлога ещё не наступило")
    await _require_earliest(session, principal, sources, revision, revision.published_at)

    timezone = (
        await session.scalars(
            select(PublicationDeliveryControl.editorial_timezone).where(
                PublicationDeliveryControl.id == DELIVERY_CONTROL_ID
            )
        )
    ).one()
    now = utc_now()
    start, end = editorial_day_bounds(timezone, now)
    used = await session.scalar(
        select(DevelopmentRelease.source_revision_id)
        .where(DevelopmentRelease.started_at >= start, DevelopmentRelease.started_at < end)
        .limit(1)
    )
    if used is not None:
        raise PublicationDeferred("Сегодня уже начат выпуск новости разработки")
    session.add(
        DevelopmentRelease(source_revision_id=revision.id, draft_id=draft.id, started_at=now)
    )
    return now
