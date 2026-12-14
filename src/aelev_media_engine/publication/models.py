from __future__ import annotations

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    CheckConstraint,
    ColumnElement,
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, column_property, mapped_column, relationship

from aelev_media_engine.db import Base
from aelev_media_engine.editorial.models import _LANGUAGE_TYPE, Language
from aelev_media_engine.security.models import EDITOR_ROLES, Actor, ActorRole

DELIVERY_CONTROL_ID = UUID("b6cda75b-fad4-4680-9826-9cc4dce286cf")
type CredentialMode = Literal["shared", "separate"]


class PublicationDeliveryControl(Base):
    __tablename__ = "publication_delivery_control"
    __table_args__ = (
        CheckConstraint(
            f"id = '{DELIVERY_CONTROL_ID}'", name="ck_publication_delivery_control_singleton"
        ),
        CheckConstraint(
            "development_daily_limit >= 0", name="ck_publication_development_daily_limit"
        ),
        CheckConstraint("external_daily_limit >= 0", name="ck_publication_external_daily_limit"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    paused: Mapped[bool]
    external_daily_limit: Mapped[int]
    development_daily_limit: Mapped[int] = mapped_column(server_default="1")
    editorial_timezone: Mapped[str] = mapped_column(String(128))


class Platform(Base):
    __tablename__ = "publication_platforms"
    __table_args__ = (
        Index(
            "uq_publication_platform_name",
            "name",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint(
            "deleted_at IS NULL OR NOT enabled", name="ck_publication_deleted_platform_disabled"
        ),
        CheckConstraint("version > 0", name="ck_publication_platform_version"),
        CheckConstraint(
            "access_only_updates >= 0 AND access_only_updates < version",
            name="ck_publication_platform_access_only_updates",
        ),
        CheckConstraint(
            "credential_mode IN ('shared', 'separate')", name="ck_publication_platform_access_mode"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(300))
    enabled: Mapped[bool]
    version: Mapped[int] = mapped_column()
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    access_only_updates: Mapped[int] = mapped_column(server_default="0")
    credential_edits: Mapped[int] = mapped_column(server_default="0")
    destination_version: Mapped[int] = column_property(version - access_only_updates)
    adapter_key: Mapped[str | None] = mapped_column(String(64))
    credential_mode: Mapped[CredentialMode] = mapped_column(String(8), server_default="shared")
    credential_generation: Mapped[int] = mapped_column(server_default="1")
    shared_credential_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("credentials.id", name="fk_publication_platform_shared_credential")
    )
    shared_credential_fields: Mapped[list[str] | None] = mapped_column(ARRAY(Text()))
    destinations: Mapped[list[Destination]] = relationship(
        lazy="selectin", order_by="Destination.language"
    )

    @property
    def edit_version(self) -> int:
        # Счётчик credential_edits учитывает переименование и замену доступа одного языка.
        # Такие правки меняют версию карточки и сохраняют общую версию маршрутов.
        return self.version + self.credential_edits


class Destination(Base):
    __tablename__ = "publication_destinations"
    __table_args__ = (
        UniqueConstraint("platform_id", "language", name="uq_publication_destination_language"),
        CheckConstraint(
            "NOT enabled OR url IS NOT NULL", name="ck_publication_destination_enabled_url"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    platform_id: Mapped[UUID] = mapped_column(ForeignKey("publication_platforms.id"))
    language: Mapped[Language] = mapped_column(_LANGUAGE_TYPE)
    url: Mapped[str | None] = mapped_column(String(2048))
    enabled: Mapped[bool]


class PublicationAccountBinding(Base):
    __tablename__ = "publication_account_bindings"
    __table_args__ = (
        UniqueConstraint(
            "destination_id", "version", name="uq_publication_account_binding_version"
        ),
        CheckConstraint("version > 0", name="ck_publication_account_binding_version"),
        CheckConstraint(
            "jsonb_typeof(options) = 'object'", name="ck_publication_account_binding_options"
        ),
    )

    credential_id: Mapped[UUID] = mapped_column(ForeignKey("credentials.id"), primary_key=True)
    destination_id: Mapped[UUID] = mapped_column(ForeignKey("publication_destinations.id"))
    adapter_key: Mapped[str] = mapped_column(String(64))
    destination_url: Mapped[str] = mapped_column(String(2048))
    version: Mapped[int]
    credential_generation: Mapped[int] = mapped_column(server_default="1")
    setup_credential_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("credentials.id", name="fk_publication_binding_setup_credential")
    )
    credential_fields: Mapped[list[str] | None] = mapped_column(ARRAY(Text()))
    options: Mapped[dict[str, JsonValue]] = mapped_column(JSONB)


class PublicationSelection(Base):
    __tablename__ = "publication_selections"
    __table_args__ = (
        CheckConstraint("version > 0", name="ck_publication_selection_version"),
        CheckConstraint(
            "jsonb_typeof(automatic_routes) = 'object'",
            name="ck_publication_selection_automatic_routes",
        ),
    )

    draft_id: Mapped[UUID] = mapped_column(ForeignKey("editorial_drafts.id"), primary_key=True)
    version: Mapped[int]
    platform_ids: Mapped[list[UUID]] = mapped_column(ARRAY(Uuid()))
    automatic_routes: Mapped[dict[str, str]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )


class PublicationVariant(Base):
    __tablename__ = "publication_variants"

    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    draft_id: Mapped[UUID] = mapped_column(ForeignKey("editorial_drafts.id"))
    destination_id: Mapped[UUID] = mapped_column(ForeignKey("publication_destinations.id"))
    title: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)
    approved_by: Mapped[UUID | None] = mapped_column(ForeignKey("actors.id"))


class PublicationApproval(Base):
    __tablename__ = "publication_approvals"
    __table_args__ = (
        UniqueConstraint("draft_id", "preview_token", name="uq_publication_approval_preview"),
        CheckConstraint(
            "draft_version > 0 AND selection_version >= 0", name="ck_publication_approval_versions"
        ),
        CheckConstraint(
            "jsonb_typeof(targets) = 'array'",
            name="ck_publication_approval_targets",
        ),
        Index("ix_publication_approval_draft_time", "draft_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    draft_id: Mapped[UUID] = mapped_column(ForeignKey("editorial_drafts.id"))
    draft_version: Mapped[int]
    selection_version: Mapped[int]
    editor_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"))
    review_id: Mapped[UUID] = mapped_column(ForeignKey("editorial_reviews.id"))
    image_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("editorial_draft_images.id", name="fk_publication_approvals_image")
    )
    preview_token: Mapped[str] = mapped_column(String(64))
    targets: Mapped[list[dict[str, object]]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    @classmethod
    def editor_active(cls) -> ColumnElement[bool]:
        return (
            select(Actor.id)
            .join(ActorRole)
            .where(Actor.id == cls.editor_id, Actor.enabled, ActorRole.role.in_(EDITOR_ROLES))
            .correlate(cls)
            .exists()
        )


class PublicationSchedule(Base):
    __tablename__ = "publication_schedules"

    draft_id: Mapped[UUID] = mapped_column(ForeignKey("editorial_drafts.id"), primary_key=True)
    approval_id: Mapped[UUID] = mapped_column(ForeignKey("publication_approvals.id"))
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    requeued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OwnReleaseRequest(Base):
    __tablename__ = "publication_own_requests"
    __table_args__ = (
        Index(
            "ix_own_requests_pending",
            "checked_at",
            "draft_id",
            postgresql_where=text("approval_id IS NULL"),
        ),
    )

    draft_id: Mapped[UUID] = mapped_column(ForeignKey("editorial_drafts.id"), primary_key=True)
    editor_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"))
    original_review_id: Mapped[UUID] = mapped_column(ForeignKey("editorial_reviews.id"))
    signature: Mapped[str] = mapped_column(String(64))
    preview_token: Mapped[str] = mapped_column(String(64))
    include_fact_citations: Mapped[bool]
    publish_now: Mapped[bool]
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    approval_id: Mapped[UUID | None] = mapped_column(ForeignKey("publication_approvals.id"))


class ExternalRelease(Base):
    __tablename__ = "publication_external_releases"

    draft_id: Mapped[UUID] = mapped_column(
        ForeignKey("publication_schedules.draft_id"), primary_key=True
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class ExternalPublicationPlan(Base):
    __tablename__ = "publication_external_plan"
    __table_args__ = (
        CheckConstraint(
            "(score IS NOT NULL AND score BETWEEN 0 AND 30 AND ranking IS NOT NULL) "
            "OR (score IS NULL AND ranking IS NULL)",
            name="ck_external_plan_rank",
        ),
        CheckConstraint(
            "(slot_at IS NULL) = (slot_until IS NULL) AND "
            "(slot_at IS NULL OR slot_at < slot_until) AND (NOT urgent OR slot_at IS NOT NULL)",
            name="ck_external_plan_slot",
        ),
        Index("ix_external_plan_slot", "slot_at"),
    )

    draft_id: Mapped[UUID] = mapped_column(ForeignKey("editorial_drafts.id"), primary_key=True)
    original_review_id: Mapped[UUID] = mapped_column(ForeignKey("editorial_reviews.id"))
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    score: Mapped[int | None]
    ranking: Mapped[dict[str, JsonValue] | None] = mapped_column(JSONB(none_as_null=True))
    slot_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    slot_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    urgent: Mapped[bool] = mapped_column(server_default=text("false"))
    requeued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PublicationDaySlot(Base):
    __tablename__ = "publication_day_slots"

    platform_id: Mapped[UUID] = mapped_column(
        ForeignKey("publication_platforms.id"), primary_key=True
    )
    day: Mapped[date] = mapped_column(primary_key=True)
    draft_id: Mapped[UUID] = mapped_column(ForeignKey("editorial_drafts.id"), primary_key=True)
    slot_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    slot_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DevelopmentRelease(Base):
    __tablename__ = "publication_development_releases"
    __table_args__ = (UniqueConstraint("draft_id", name="uq_development_release_draft"),)

    source_revision_id: Mapped[UUID] = mapped_column(
        ForeignKey("source_revisions.id"), primary_key=True
    )
    draft_id: Mapped[UUID] = mapped_column(ForeignKey("publication_schedules.draft_id"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class DevelopmentPlatformRelease(Base):
    __tablename__ = "publication_development_platform_releases"
    __table_args__ = (Index("ix_development_platform_day", "platform_id", "started_at"),)

    platform_id: Mapped[UUID] = mapped_column(
        ForeignKey("publication_platforms.id"), primary_key=True
    )
    draft_id: Mapped[UUID] = mapped_column(
        ForeignKey("publication_schedules.draft_id"), primary_key=True
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


type ManualDeliveryState = Literal["started", "published", "cancelled", "absent"]


class ManualDeliveryAttempt(Base):
    __tablename__ = "publication_manual_attempts"
    __table_args__ = (
        Index(
            "uq_manual_attempt_current_approval_destination",
            "approval_id",
            "destination_id",
            unique=True,
            postgresql_where=text("state <> 'absent'"),
        ),
        UniqueConstraint("retry_from_id", name="uq_manual_attempt_retry_from"),
        CheckConstraint(
            "retry_from_id IS NULL OR (retry_from_id <> id AND started_at IS NOT NULL)",
            name="ck_manual_attempt_retry_from",
        ),
        Index(
            "uq_manual_attempt_active_destination",
            "draft_id",
            "destination_id",
            "destination_url_digest",
            unique=True,
            postgresql_where=text("state IN ('started', 'published')"),
        ),
        CheckConstraint(
            "state IN ('started', 'published', 'cancelled', 'absent')",
            name="ck_manual_attempt_state",
        ),
        CheckConstraint(
            "(state = 'published') = (publication_url IS NOT NULL)", name="ck_manual_attempt_url"
        ),
        CheckConstraint(
            "(started_at IS NULL) = (started_by IS NULL) AND "
            "(state = 'cancelled' OR started_at IS NOT NULL)",
            name="ck_manual_attempt_start",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    draft_id: Mapped[UUID] = mapped_column(ForeignKey("publication_schedules.draft_id"))
    approval_id: Mapped[UUID] = mapped_column(ForeignKey("publication_approvals.id"))
    destination_id: Mapped[UUID] = mapped_column(ForeignKey("publication_destinations.id"))
    destination_url: Mapped[str] = mapped_column(String(2048))
    destination_url_digest: Mapped[bytes] = mapped_column(LargeBinary(32))
    state: Mapped[ManualDeliveryState] = mapped_column(String(10))
    started_by: Mapped[UUID | None] = mapped_column(ForeignKey("actors.id"))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    publication_url: Mapped[str | None] = mapped_column(String(2048))
    retry_from_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("publication_manual_attempts.id", name="fk_manual_attempt_retry_from")
    )
