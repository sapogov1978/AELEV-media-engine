from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base


class Source(Base):
    __tablename__ = "sources"
    __table_args__ = (
        UniqueConstraint("adapter", "external_id", name="uq_sources_adapter_external"),
        CheckConstraint("kind IN ('development', 'external')", name="ck_sources_kind"),
        CheckConstraint(
            "status IN ('candidate', 'active', 'paused', 'archived')", name="ck_sources_status"
        ),
        CheckConstraint(
            "access IN ('unverified', 'public', 'authorized', 'revoked', 'editor_provided')",
            name="ck_sources_access",
        ),
        CheckConstraint(
            "kind <> 'development' OR (adapter = 'github' AND access <> 'authorized')",
            name="ck_sources_development",
        ),
        CheckConstraint(
            "status <> 'active' OR access IN ('public', 'authorized') "
            "OR (adapter = 'manual' AND access = 'editor_provided')",
            name="ck_sources_active_access",
        ),
        CheckConstraint(
            "policy_version > 0 AND observation_number >= 0", name="ck_sources_versions"
        ),
        CheckConstraint(
            "poll_interval_seconds IS NULL OR poll_interval_seconds > 0",
            name="ck_sources_interval",
        ),
        Index("ix_sources_kind_status", "kind", "status"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    adapter: Mapped[str] = mapped_column(String(40))
    external_id: Mapped[str] = mapped_column(String(512))
    display_name: Mapped[str] = mapped_column(String(300))
    url: Mapped[str] = mapped_column(String(2048))
    kind: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16))
    access: Mapped[str] = mapped_column(String(16))
    permissions: Mapped[list[str]] = mapped_column(ARRAY(String(5)))
    credential_id: Mapped[UUID | None] = mapped_column(ForeignKey("credentials.id"))
    poll_interval_seconds: Mapped[int | None]
    poll_job_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("jobs.id", name="fk_sources_poll_job", ondelete="SET NULL")
    )
    cursor: Mapped[str | None] = mapped_column(String(2048))
    policy_version: Mapped[int]
    observation_number: Mapped[int] = mapped_column(BigInteger)
    last_read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    initial_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SourceHistory(Base):
    __tablename__ = "source_history"
    __table_args__ = (CheckConstraint("version > 0", name="ck_source_history_version"),)

    source_id: Mapped[UUID] = mapped_column(ForeignKey("sources.id"), primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    actor_id: Mapped[UUID | None] = mapped_column(ForeignKey("actors.id"))
    credential_id: Mapped[UUID | None] = mapped_column(ForeignKey("credentials.id"))
    action: Mapped[str] = mapped_column(String(24))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    settings: Mapped[dict[str, object]] = mapped_column(JSONB)


class SourceRevision(Base):
    __tablename__ = "source_revisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["source_id", "source_version"],
            ["source_history.source_id", "source_history.version"],
            name="fk_source_revisions_policy",
        ),
        UniqueConstraint(
            "source_id", "external_id", "revision", name="uq_source_revisions_external_revision"
        ),
        UniqueConstraint("job_id", name="uq_source_revisions_job"),
        CheckConstraint("observation_number > 0", name="ck_source_revisions_observation"),
        Index("ix_source_revisions_observation", "source_id", "external_id", "observation_number"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID]
    source_version: Mapped[int]
    source_name: Mapped[str] = mapped_column(String(300))
    source_external_id: Mapped[str] = mapped_column(String(512))
    external_id: Mapped[str] = mapped_column(String(512))
    revision: Mapped[str] = mapped_column(String(512))
    url: Mapped[str] = mapped_column(String(2048))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    prepared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    observation_number: Mapped[int] = mapped_column(BigInteger)
    deleted: Mapped[bool]
    telegram_protected_content: Mapped[bool | None]
    title: Mapped[str | None] = mapped_column(String(300))
    text: Mapped[str | None] = mapped_column(Text)
    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id"))
