from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base
from aelev_media_engine.editorial.models import _LANGUAGE_TYPE, Language


class AnalyticsPublication(Base):
    __tablename__ = "analytics_publications"
    __table_args__ = (
        CheckConstraint(
            "language IN ('ru', 'sr-Latn', 'en')", name="ck_analytics_publication_language"
        ),
        Index("ix_analytics_publication_confirmed", "confirmed_at", "attempt_id"),
    )

    attempt_id: Mapped[UUID] = mapped_column(
        ForeignKey("publication_automatic_attempts.id"), primary_key=True
    )
    draft_id: Mapped[UUID] = mapped_column(ForeignKey("editorial_drafts.id"))
    approval_id: Mapped[UUID] = mapped_column(ForeignKey("publication_approvals.id"))
    platform_id: Mapped[UUID] = mapped_column(ForeignKey("publication_platforms.id"))
    platform_name: Mapped[str] = mapped_column(String(300))
    language: Mapped[Language] = mapped_column(_LANGUAGE_TYPE)
    title: Mapped[str | None] = mapped_column(String(300))
    topic: Mapped[str | None] = mapped_column(String(160))
    tags: Mapped[list[str]] = mapped_column(ARRAY(String(65)))
    source_url: Mapped[str | None] = mapped_column(String(2048))
    adapter_key: Mapped[str] = mapped_column(String(64))
    provider_reference: Mapped[str] = mapped_column(String(512))
    provider_post_id: Mapped[str | None] = mapped_column(String(128))
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MetricSnapshot(Base):
    __tablename__ = "analytics_metric_snapshots"
    __table_args__ = (
        CheckConstraint("schema_version > 0", name="ck_analytics_snapshot_version"),
        CheckConstraint("measured_at <= collected_at", name="ck_analytics_snapshot_time"),
        CheckConstraint("jsonb_typeof(metrics) = 'object'", name="ck_analytics_snapshot_metrics"),
        Index("ix_analytics_snapshot_time", "attempt_id", "measured_at", "collection_id"),
    )

    attempt_id: Mapped[UUID] = mapped_column(
        ForeignKey("analytics_publications.attempt_id"), primary_key=True
    )
    collection_id: Mapped[UUID] = mapped_column(primary_key=True)
    collected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    measured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source: Mapped[str] = mapped_column(String(64))
    schema_version: Mapped[int]
    metrics: Mapped[dict[str, dict[str, object]]] = mapped_column(JSONB)
    click_url: Mapped[str | None] = mapped_column(String(2048))
