from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    ColumnElement,
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    String,
    UniqueConstraint,
    func,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base
from aelev_media_engine.publication.control_transport import ControlRejection, ControlState

type AutomaticAttemptState = Literal["reserved", "accepted", "unknown", "published", "absent"]
OCCUPIED_AUTOMATIC_STATES = ("reserved", "accepted", "unknown", "published")


class AutomaticDeliveryIntent(Base):
    __tablename__ = "publication_automatic_intents"
    __table_args__ = (
        UniqueConstraint("approval_id", "destination_id", name="uq_automatic_intent_target"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    draft_id: Mapped[UUID] = mapped_column(ForeignKey("publication_schedules.draft_id"))
    approval_id: Mapped[UUID] = mapped_column(ForeignKey("publication_approvals.id"))
    destination_id: Mapped[UUID] = mapped_column(ForeignKey("publication_destinations.id"))
    route_id: Mapped[UUID] = mapped_column(ForeignKey("publication_control_routes.id"))
    destination_url: Mapped[str] = mapped_column(String(2048))
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    development_target: Mapped[dict[str, object] | None] = mapped_column(JSONB(none_as_null=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AutomaticDeliveryAttempt(Base):
    __tablename__ = "publication_automatic_attempts"
    __table_args__ = (
        CheckConstraint("send_number > 0", name="ck_automatic_attempt_send_number"),
        CheckConstraint(
            "state IN ('reserved', 'accepted', 'unknown', 'published', 'absent')",
            name="ck_automatic_attempt_state",
        ),
        CheckConstraint(
            "state <> 'published' OR provider_reference IS NOT NULL",
            name="ck_automatic_attempt_published_reference",
        ),
        CheckConstraint(
            "provider_post_id IS NULL OR state = 'published'",
            name="ck_automatic_attempt_provider_post",
        ),
        Index(
            "uq_automatic_attempt_occupied_account",
            "draft_id",
            "destination_url_digest",
            unique=True,
            postgresql_where=text("state IN ('reserved', 'accepted', 'unknown', 'published')"),
        ),
        Index(
            "uq_automatic_attempt_published_reference",
            "destination_url_digest",
            "provider_reference",
            unique=True,
            postgresql_where=text("state = 'published'"),
        ),
        Index(
            "uq_automatic_attempt_provider_post",
            "destination_url_digest",
            "adapter_key",
            "provider_post_id",
            unique=True,
            postgresql_where=text("provider_post_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    intent_id: Mapped[UUID] = mapped_column(
        ForeignKey("publication_automatic_intents.id"), unique=True
    )
    draft_id: Mapped[UUID] = mapped_column(ForeignKey("publication_schedules.draft_id"))
    destination_id: Mapped[UUID] = mapped_column(ForeignKey("publication_destinations.id"))
    destination_url: Mapped[str] = mapped_column(String(2048))
    destination_url_digest: Mapped[bytes] = mapped_column(LargeBinary(32))
    adapter_key: Mapped[str] = mapped_column(String(64))
    request_snapshot: Mapped[dict[str, object]] = mapped_column(JSONB)
    state: Mapped[AutomaticAttemptState] = mapped_column(String(10))
    prepared_media_reference: Mapped[str | None] = mapped_column(String(512))
    provider_reference: Mapped[str | None] = mapped_column(String(512))
    provider_post_id: Mapped[str | None] = mapped_column(String(128))
    rejection: Mapped[ControlRejection | None] = mapped_column(String(32))
    send_number: Mapped[int]
    retry_not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AutomaticDeliveryObservation(Base):
    __tablename__ = "publication_automatic_observations"
    __table_args__ = (
        CheckConstraint("send_number > 0", name="ck_automatic_observation_send_number"),
        CheckConstraint(
            "state IN ('accepted', 'unknown', 'published', 'absent')",
            name="ck_automatic_observation_state",
        ),
        CheckConstraint(
            "state <> 'published' OR provider_reference IS NOT NULL",
            name="ck_automatic_observation_published_reference",
        ),
        Index("ix_automatic_observation_history", "attempt_id", "observed_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    attempt_id: Mapped[UUID] = mapped_column(ForeignKey("publication_automatic_attempts.id"))
    rejection: Mapped[ControlRejection | None] = mapped_column(String(32))
    send_number: Mapped[int]
    state: Mapped[ControlState] = mapped_column(String(10))
    provider_reference: Mapped[str | None] = mapped_column(String(512))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


def automatic_publication_time(
    *, prefer_provider_time: bool = False
) -> ColumnElement[datetime | None]:
    observed_at = func.min(AutomaticDeliveryObservation.observed_at)
    timestamp = (
        func.coalesce(func.min(AutomaticDeliveryObservation.published_at), observed_at)
        if prefer_provider_time
        else observed_at
    )
    return (
        select(timestamp)
        .where(
            AutomaticDeliveryObservation.attempt_id == AutomaticDeliveryAttempt.id,
            AutomaticDeliveryObservation.send_number == AutomaticDeliveryAttempt.send_number,
            AutomaticDeliveryObservation.state == "published",
            AutomaticDeliveryObservation.provider_reference
            == AutomaticDeliveryAttempt.provider_reference,
        )
        .correlate(AutomaticDeliveryAttempt)
        .scalar_subquery()
    )
