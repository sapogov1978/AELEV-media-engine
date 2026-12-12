from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import ColumnElement, Interval, func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.publication.models import (
    ExternalPublicationPlan,
    ExternalRelease,
    ManualDeliveryAttempt,
    PublicationSchedule,
)

EXTERNAL_LIFETIME = timedelta(days=14)


def effective_requeue() -> ColumnElement[datetime | None]:
    """План хранит возврат с рейтингом, расписание хранит возврат без рейтинга."""
    return func.coalesce(ExternalPublicationPlan.requeued_at, PublicationSchedule.requeued_at)


async def draft_requeue_time(
    session: AsyncSession, draft_id: UUID, *, revision_id: UUID | None = None
) -> datetime | None:
    statement = (
        select(effective_requeue())
        .select_from(Draft)
        .outerjoin(ExternalPublicationPlan, ExternalPublicationPlan.draft_id == Draft.id)
        .outerjoin(PublicationSchedule, PublicationSchedule.draft_id == Draft.id)
        .where(Draft.id == draft_id)
    )
    if revision_id is not None:
        statement = statement.where(Draft.source_revision_id == revision_id)
    return await session.scalar(statement)


def publication_deadline(*, ranked: bool = False) -> ColumnElement[datetime]:
    # 336 часов дают тот же срок, что timedelta в UTC, при любой зоне базы.
    returned_at = effective_requeue() if ranked else PublicationSchedule.requeued_at
    return func.coalesce(returned_at, Draft.published_at) + literal_column(
        "INTERVAL '336 hours'", type_=Interval()
    )


def expired_unpublished(now: datetime, *, ranked: bool = False) -> ColumnElement[bool]:
    from aelev_media_engine.publication.automatic_models import AutomaticDeliveryAttempt

    return (
        (Draft.kind == MaterialKind.EXTERNAL)
        & (publication_deadline(ranked=ranked) <= now)
        & ~select(ExternalRelease.draft_id).where(ExternalRelease.draft_id == Draft.id).exists()
        & ~select(AutomaticDeliveryAttempt.id)
        .where(AutomaticDeliveryAttempt.draft_id == Draft.id)
        .exists()
        & ~select(ManualDeliveryAttempt.id)
        .where(
            ManualDeliveryAttempt.draft_id == Draft.id,
            ManualDeliveryAttempt.started_at.is_not(None),
        )
        .exists()
    )
