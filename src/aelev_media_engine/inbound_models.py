from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, String, UniqueConstraint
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
