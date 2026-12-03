from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, UniqueConstraint, Uuid
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from aelev_media_engine.db import Base
from aelev_media_engine.editorial.models import _LANGUAGE_TYPE, Language

DELIVERY_CONTROL_ID = UUID("b6cda75b-fad4-4680-9826-9cc4dce286cf")


class PublicationDeliveryControl(Base):
    __tablename__ = "publication_delivery_control"
    __table_args__ = (
        CheckConstraint(
            f"id = '{DELIVERY_CONTROL_ID}'", name="ck_publication_delivery_control_singleton"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    paused: Mapped[bool]


class Platform(Base):
    __tablename__ = "publication_platforms"
    __table_args__ = (
        UniqueConstraint("name", name="uq_publication_platform_name"),
        CheckConstraint("version > 0", name="ck_publication_platform_version"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(300))
    enabled: Mapped[bool]
    version: Mapped[int]
    destinations: Mapped[list[Destination]] = relationship(
        lazy="selectin", order_by="Destination.language"
    )


class Destination(Base):
    __tablename__ = "publication_destinations"
    __table_args__ = (
        UniqueConstraint("platform_id", "language", name="uq_publication_destination_language"),
        CheckConstraint(
            "language IN ('ru', 'sr-Latn', 'en')", name="ck_publication_destination_language"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    platform_id: Mapped[UUID] = mapped_column(ForeignKey("publication_platforms.id"))
    language: Mapped[Language] = mapped_column(_LANGUAGE_TYPE)
    url: Mapped[str] = mapped_column(String(2048))
    enabled: Mapped[bool]


class PublicationSelection(Base):
    __tablename__ = "publication_selections"
    __table_args__ = (CheckConstraint("version > 0", name="ck_publication_selection_version"),)

    draft_id: Mapped[UUID] = mapped_column(ForeignKey("editorial_drafts.id"), primary_key=True)
    version: Mapped[int]
    platform_ids: Mapped[list[UUID]] = mapped_column(ARRAY(Uuid()))


class PublicationApproval(Base):
    __tablename__ = "publication_approvals"
    __table_args__ = (
        UniqueConstraint("draft_id", "preview_token", name="uq_publication_approval_preview"),
        CheckConstraint(
            "draft_version > 0 AND selection_version > 0", name="ck_publication_approval_versions"
        ),
        CheckConstraint(
            "jsonb_typeof(targets) = 'array' AND targets <> '[]'::jsonb",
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
