from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import CheckConstraint, DateTime, Enum, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base

type JobPayload = dict[str, JsonValue]


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    DEAD_LETTER = "dead_letter"


class AttemptState(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    RETRY = "retry"
    DEAD_LETTER = "dead_letter"
    EXPIRED = "expired"


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("kind", "idempotency_key", name="uq_jobs_kind_idempotency"),
        CheckConstraint("length(kind) > 0", name="ck_jobs_kind_present"),
        CheckConstraint("length(idempotency_key) > 0", name="ck_jobs_key_present"),
        CheckConstraint("jsonb_typeof(payload) = 'object'", name="ck_jobs_payload_object"),
        CheckConstraint(
            "max_attempts >= 1 AND attempts >= 0 AND attempts <= max_attempts",
            name="ck_jobs_attempts",
        ),
        CheckConstraint(
            "(state = 'running' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL) "
            "OR (state <> 'running' AND lease_token IS NULL AND lease_expires_at IS NULL)",
            name="ck_jobs_lease_state",
        ),
        Index(
            "ix_jobs_queued", "available_at", "id", postgresql_where=sql_text("state = 'queued'")
        ),
        Index(
            "ix_jobs_running",
            "lease_expires_at",
            "id",
            postgresql_where=sql_text("state = 'running'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(80))
    idempotency_key: Mapped[str] = mapped_column(String(200))
    payload: Mapped[JobPayload] = mapped_column(JSONB)
    state: Mapped[JobState] = mapped_column(
        Enum(
            JobState,
            values_callable=lambda states: [state.value for state in states],
            native_enum=False,
            create_constraint=True,
            name="ck_jobs_state",
        )
    )
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    max_attempts: Mapped[int]
    attempts: Mapped[int]
    lease_token: Mapped[UUID | None]
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class JobAttempt(Base):
    __tablename__ = "job_attempts"
    __table_args__ = (
        UniqueConstraint("lease_token", name="uq_job_attempts_lease_token"),
        CheckConstraint("number >= 1", name="ck_job_attempts_number"),
        CheckConstraint(
            "(state = 'running' AND finished_at IS NULL) "
            "OR (state <> 'running' AND finished_at IS NOT NULL)",
            name="ck_job_attempts_finished_state",
        ),
    )

    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id"), primary_key=True)
    number: Mapped[int] = mapped_column(primary_key=True)
    lease_token: Mapped[UUID]
    state: Mapped[AttemptState] = mapped_column(
        Enum(
            AttemptState,
            values_callable=lambda states: [state.value for state in states],
            native_enum=False,
            create_constraint=True,
            name="ck_job_attempts_state",
        )
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(32))
