from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base

type InboundProvider = Literal["github", "telegram", "tick"]


class InboundEvent(Base):
    __tablename__ = "inbound_events"
    __table_args__ = (
        UniqueConstraint("provider", "external_id", name="uq_inbound_events_provider_id"),
        CheckConstraint(
            "provider IN ('github', 'telegram', 'tick')", name="ck_inbound_events_provider"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    provider: Mapped[InboundProvider] = mapped_column(String(16))
    external_id: Mapped[str] = mapped_column(String(36))
    event_name: Mapped[str] = mapped_column(String(64))
    body_sha256: Mapped[str] = mapped_column(String(64))
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class InboundTickBatch(Base):
    __tablename__ = "inbound_tick_batches"
    __table_args__ = (
        CheckConstraint("jobs_left BETWEEN 0 AND 100", name="ck_inbound_tick_batches_jobs_left"),
        CheckConstraint(
            "(lease_token IS NULL) = (lease_expires_at IS NULL)",
            name="ck_inbound_tick_batches_lease",
        ),
        CheckConstraint(
            "(completed_at IS NULL AND jobs_left > 0) OR "
            "(completed_at IS NOT NULL AND jobs_left = 0 AND lease_token IS NULL)",
            name="ck_inbound_tick_batches_completion",
        ),
    )

    event_id: Mapped[UUID] = mapped_column(ForeignKey("inbound_events.id"), primary_key=True)
    jobs_left: Mapped[int]
    lease_token: Mapped[UUID | None]
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
