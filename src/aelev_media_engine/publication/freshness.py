from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, Interval, func, literal_column, select
from sqlalchemy.orm import InstrumentedAttribute

from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.publication.models import (
    ExternalPublicationPlan,
    ExternalRelease,
    ManualDeliveryAttempt,
    PublicationSchedule,
)

EXTERNAL_LIFETIME = timedelta(days=14)


def publication_deadline(*, ranked: bool = False) -> ColumnElement[datetime]:
    # 336 часов дают тот же срок, что timedelta в UTC, при любой зоне базы.
    dates: tuple[InstrumentedAttribute[datetime | None], ...] = (
        PublicationSchedule.requeued_at,
        Draft.published_at,
    )
    if ranked:
        dates = (ExternalPublicationPlan.requeued_at, *dates)
    return func.coalesce(*dates) + literal_column("INTERVAL '336 hours'", type_=Interval())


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
