from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, Interval, func, literal_column, select

from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.publication.models import (
    ExternalRelease,
    ManualDeliveryAttempt,
    PublicationSchedule,
)

EXTERNAL_LIFETIME = timedelta(days=14)


def publication_deadline() -> ColumnElement[datetime]:
    # 336 часов дают тот же срок, что timedelta в UTC, при любой зоне базы.
    return func.coalesce(PublicationSchedule.requeued_at, Draft.published_at) + literal_column(
        "INTERVAL '336 hours'", type_=Interval()
    )


def expired_unpublished(now: datetime) -> ColumnElement[bool]:
    from aelev_media_engine.publication.automatic_models import AutomaticDeliveryAttempt

    return (
        (Draft.kind == MaterialKind.EXTERNAL)
        & (publication_deadline() <= now)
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
