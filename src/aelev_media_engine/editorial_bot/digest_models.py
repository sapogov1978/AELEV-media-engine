from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base

type DigestDeliveryState = Literal["reserved", "sent", "unknown", "rejected", "rate_limited"]


class EditorialBotDelivery(Base):
    __tablename__ = "editorial_bot_deliveries"
    __table_args__ = (
        CheckConstraint(
            "state IN ('reserved', 'sent', 'unknown', 'rejected', 'rate_limited')",
            name="ck_editorial_bot_deliveries_state",
        ),
        CheckConstraint(
            "(state = 'rate_limited') = (retry_at IS NOT NULL)",
            name="ck_editorial_bot_deliveries_retry",
        ),
        Index(
            "ix_editorial_bot_deliveries_retry",
            "retry_at",
            postgresql_where=text("retry_at IS NOT NULL"),
        ),
    )

    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id"), primary_key=True)
    state: Mapped[DigestDeliveryState] = mapped_column(String(16))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
