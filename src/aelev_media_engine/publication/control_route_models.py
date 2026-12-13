from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base
from aelev_media_engine.editorial.models import _LANGUAGE_TYPE, Language

type ControlAttemptState = Literal["reserved", "accepted", "unknown", "published", "absent"]


class ControlRoute(Base):
    __tablename__ = "publication_control_routes"
    __table_args__ = (
        UniqueConstraint("destination_id", "version", name="uq_control_route_destination_version"),
        CheckConstraint("version > 0 AND platform_version > 0", name="ck_control_route_versions"),
        CheckConstraint(
            "(proposed_platform_version > 0 AND proposed_platform_version < platform_version)"
            " AND (proposed_version IS NULL OR (proposed_platform_version IS NOT NULL"
            " AND proposed_version > 0 AND proposed_version < version))",
            name="ck_control_route_proposed_version",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    destination_id: Mapped[UUID] = mapped_column(ForeignKey("publication_destinations.id"))
    version: Mapped[int]
    platform_version: Mapped[int]
    proposed_version: Mapped[int | None]
    proposed_platform_version: Mapped[int | None]
    destination_url: Mapped[str] = mapped_column(String(2048))
    language: Mapped[Language] = mapped_column(_LANGUAGE_TYPE)
    adapter_key: Mapped[str] = mapped_column(String(64))
    credential_ref: Mapped[str] = mapped_column(String(128))
    proposed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    qualified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ControlApproval(Base):
    __tablename__ = "publication_control_approvals"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    route_id: Mapped[UUID] = mapped_column(ForeignKey("publication_control_routes.id"), unique=True)
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"))
    title: Mapped[str | None] = mapped_column(String(300))
    text: Mapped[str] = mapped_column(Text)
    content_digest: Mapped[str] = mapped_column(String(64))
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ControlAttempt(Base):
    __tablename__ = "publication_control_attempts"
    __table_args__ = (
        CheckConstraint(
            "state IN ('reserved', 'accepted', 'unknown', 'published', 'absent')",
            name="ck_control_attempt_state",
        ),
        CheckConstraint(
            "state <> 'published' OR provider_reference IS NOT NULL",
            name="ck_control_attempt_published_reference",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    approval_id: Mapped[UUID] = mapped_column(
        ForeignKey("publication_control_approvals.id"), unique=True
    )
    state: Mapped[ControlAttemptState] = mapped_column(String(10))
    rejection: Mapped[str | None] = mapped_column(String(32))
    provider_reference: Mapped[str | None] = mapped_column(String(512))
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
