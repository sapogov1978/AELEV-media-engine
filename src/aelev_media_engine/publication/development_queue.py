from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, any_, func, literal, or_, select, tuple_
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

from aelev_media_engine.editorial.development_news import (
    FILTERED_DECISIONS,
    RESELECT_NEWS_KIND,
    Decision,
    DevelopmentProposal,
)
from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.editorial.review import get_review
from aelev_media_engine.editorial.review_models import ReviewDecision
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.publication.automatic_models import AutomaticDeliveryAttempt
from aelev_media_engine.publication.external_quota import editorial_day_bounds
from aelev_media_engine.publication.models import (
    DELIVERY_CONTROL_ID,
    Destination,
    DevelopmentPlatformRelease,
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
    removed_revision,
    revision_drafts_deleted,
)

DEFAULT_DEVELOPMENT_TAG = "Development"


@dataclass(frozen=True, slots=True)
class PendingDevelopmentNews:
    draft_id: UUID | None
    revision_id: UUID
    url: str
    published_at: datetime
    preparation: Decision | None
    job_state: JobState | None


async def lock_development_queue(session: AsyncSession, revision_id: UUID | None) -> list[Source]:
    """Блокировать состав источников и их состояние до блокировки отдельного черновика."""
    await lock_development_selection(session)
    # Предпросмотр требует блокировку на запись строки источника. Берём её в общем порядке.
    sources = await active_development_sources(session, write_lock=True)
    source_id = await session.scalar(
        select(SourceRevision.source_id).where(SourceRevision.id == revision_id)
    )
    if (
        source_id not in {source.id for source in sources}
        and await session.get(DevelopmentRelease, revision_id) is None
    ):
        raise PublicationConflict("Источник новости отсутствует в очереди разработки")
    return sources


def development_skipped_on_platform(
    platform_id: UUID | InstrumentedAttribute[UUID],
) -> ColumnElement[bool]:
    """Все настроенные каналы площадки исключены выбором языков или выбором каналов."""
    channel = aliased(Destination)
    configured = (
        select(channel.id)
        .where(channel.platform_id == platform_id, channel.enabled, channel.url.is_not(None))
        .correlate_except(channel)
    )
    eligible = configured.where(
        channel.language == any_(func.coalesce(Draft.release_languages, Draft.working_languages)),
        ~Draft.excluded_development_channels.contains(array([channel.id])),
    )
    return configured.exists() & ~eligible.exists()


async def pending_development_news(
    session: AsyncSession,
    principal: Principal,
    sources: list[Source],
    *,
    platform_id: UUID,
    before: SourceRevision | None = None,
) -> AsyncIterator[PendingDevelopmentNews]:
    """Прочитать события, которые ещё могут занять место в очереди."""
    operations = [SourceOperation.STORE.value, SourceOperation.MODEL.value]
    query = (
        current_development_revisions(sources)
        .where(~revision_drafts_deleted())
        .with_only_columns(
            Draft.id,
            SourceRevision.id,
            SourceRevision.url,
            SourceRevision.published_at,
            DevelopmentProposal.decision,
            Job.state,
            maintain_column_froms=True,
        )
        .outerjoin(DevelopmentProposal, DevelopmentProposal.source_revision_id == SourceRevision.id)
        .outerjoin(Job, Job.id == DevelopmentProposal.job_id)
        .outerjoin(
            Draft,
            (Draft.source_revision_id == SourceRevision.id)
            & (Draft.kind == MaterialKind.DEVELOPMENT)
            & Draft.deleted_at.is_(None)
            & (Draft.archived_at.is_(None) | Job.kind.is_distinct_from(RESELECT_NEWS_KIND)),
        )
        .outerjoin(DevelopmentRelease, DevelopmentRelease.source_revision_id == SourceRevision.id)
        .where(
            SourceRevision.published_at.is_not(None),
            DevelopmentRelease.source_revision_id.is_(None),
            Draft.id.is_(None) | ~development_skipped_on_platform(platform_id),
            Draft.id.is_not(None)
            | (
                (
                    DevelopmentProposal.decision.is_(None)
                    | DevelopmentProposal.decision.not_in(FILTERED_DECISIONS)
                )
                & SourceRevision.text.is_not(None)
                & Source.permissions.contains(operations)
                & SourceHistory.settings["permissions"].contains(operations)
            ),
        )
    )
    if before is not None:
        order = tuple_(
            SourceRevision.published_at,
            SourceRevision.source_external_id,
            SourceRevision.external_id,
            SourceRevision.id,
        )
        requested = tuple_(
            literal(before.published_at),
            literal(before.source_external_id),
            literal(before.external_id),
            literal(before.id),
        )
        query = query.where(order < requested)
    rows = await session.execute(query)
    for draft_id, revision_id, url, published_at, preparation, job_state in rows:
        assert published_at is not None
        if draft_id is not None:
            review = await get_review(session, principal, draft_id, lock=before is not None)
            decision = review.decision or review.original_decision
            if review.draft.archived_at is not None or (
                decision is not None and decision.decision is ReviewDecision.REJECTED
            ):
                continue
        yield PendingDevelopmentNews(
            draft_id, revision_id, url, published_at, preparation, job_state
        )


async def _require_earliest(
    session: AsyncSession,
    principal: Principal,
    sources: list[Source],
    revision: SourceRevision,
    platform_id: UUID,
) -> None:
    async for news in pending_development_news(
        session, principal, sources, platform_id=platform_id, before=revision
    ):
        if news.draft_id is None and (
            news.job_state is JobState.DEAD_LETTER or news.preparation == "unavailable"
        ):
            raise PublicationDeferred(
                "Автоматическая подготовка более ранней новости не завершилась. "
                f"Создайте черновик по записи {news.revision_id} через "
                "/api/v1/content/from-source. "
                f"Ченджлог {news.url}"
            )
        raise PublicationDeferred(
            "Сначала завершите разбор или начните выпуск более ранней новости. "
            f"Запись {news.revision_id} в ченджлоге {news.url}"
        )


def platform_archive_head(platform_id: UUID | InstrumentedAttribute[UUID]) -> ColumnElement[UUID]:
    """Первая новость истории, которая ждёт отправки или сверки на площадке."""
    started = (
        select(DevelopmentPlatformRelease.draft_id)
        .where(
            DevelopmentPlatformRelease.platform_id == platform_id,
            DevelopmentPlatformRelease.draft_id == DevelopmentRelease.draft_id,
        )
        .correlate_except(DevelopmentPlatformRelease)
        .exists()
    )
    unresolved = (
        select(AutomaticDeliveryAttempt.id)
        .join(Destination, Destination.id == AutomaticDeliveryAttempt.destination_id)
        .where(
            Destination.platform_id == platform_id,
            AutomaticDeliveryAttempt.draft_id == DevelopmentRelease.draft_id,
            AutomaticDeliveryAttempt.state.in_(("reserved", "unknown", "absent")),
            ~Draft.excluded_development_channels.contains(array([Destination.id])),
        )
        .correlate_except(AutomaticDeliveryAttempt, Destination)
        .exists()
    )
    return (
        select(DevelopmentRelease.source_revision_id)
        .join(SourceRevision, SourceRevision.id == DevelopmentRelease.source_revision_id)
        .join(Draft, Draft.id == DevelopmentRelease.draft_id)
        .where(
            ~removed_revision(),
            Draft.deleted_at.is_(None),
            ~development_skipped_on_platform(platform_id),
            or_(~started, unresolved),
        )
        .order_by(
            SourceRevision.published_at,
            SourceRevision.source_external_id,
            SourceRevision.external_id,
            SourceRevision.id,
        )
        .limit(1)
        .correlate_except(DevelopmentRelease, SourceRevision, Draft)
        .scalar_subquery()
    )


async def reserve_development_release(
    session: AsyncSession,
    principal: Principal,
    draft: Draft,
    sources: list[Source],
    platform_id: UUID,
    *,
    now: datetime,
) -> datetime:
    """Зарезервировать начало выпуска с уже удерживаемыми блокировками очереди и черновика."""
    if draft.source_revision_id is None:
        raise PublicationConflict("Для новости требуется датированная запись ченджлога")
    if await session.scalar(
        select(removed_revision())
        .select_from(SourceRevision)
        .where(SourceRevision.id == draft.source_revision_id)
    ):
        raise PublicationConflict("Источник новости удалён")
    existing = await session.get(DevelopmentRelease, draft.source_revision_id)
    if existing is not None and existing.draft_id != draft.id:
        raise PublicationConflict("Эта запись ченджлога уже вошла в другой выпуск")
    if await session.get(DevelopmentPlatformRelease, (platform_id, draft.id)) is not None:
        return now
    revision = await session.get(SourceRevision, draft.source_revision_id)
    if revision is None or revision.published_at is None:
        raise PublicationConflict("Для новости требуется датированная запись ченджлога")
    if existing is None:
        source = next((source for source in sources if source.id == revision.source_id), None)
        if source is None:
            raise PublicationConflict("Источник новости отсутствует в очереди разработки")
        if source.initial_completed_at is None:
            raise PublicationDeferred(
                "Дождитесь завершения первичного импорта репозитория этой новости"
            )
    await _require_earliest(session, principal, sources, revision, platform_id)
    if revision.published_at > now:
        raise PublicationDeferred("Время события ченджлога ещё не наступило")
    head_id = await session.scalar(select(platform_archive_head(platform_id)))
    head = (
        await session.get(SourceRevision, head_id) if head_id and head_id != revision.id else None
    )
    if (
        head is not None
        and head.published_at is not None
        and (head.published_at, head.source_external_id, head.external_id, head.id)
        < (revision.published_at, revision.source_external_id, revision.external_id, revision.id)
    ):
        raise PublicationDeferred("На этой площадке сначала выйдет более ранняя новость разработки")
    control = await session.get_one(PublicationDeliveryControl, DELIVERY_CONTROL_ID)
    start, end = editorial_day_bounds(control.editorial_timezone, now)
    used = await session.scalar(
        select(func.count())
        .select_from(DevelopmentPlatformRelease)
        .where(
            DevelopmentPlatformRelease.platform_id == platform_id,
            DevelopmentPlatformRelease.started_at >= start,
            DevelopmentPlatformRelease.started_at < end,
        )
    )
    if (used or 0) >= control.development_daily_limit:
        raise PublicationDeferred("Суточный лимит новостей разработки на площадке исчерпан")
    if existing is None:
        session.add(
            DevelopmentRelease(source_revision_id=revision.id, draft_id=draft.id, started_at=now)
        )
    session.add(
        DevelopmentPlatformRelease(platform_id=platform_id, draft_id=draft.id, started_at=now)
    )
    return now
