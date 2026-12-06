"""Схема счётчика для совместимости с предыдущей версией приложения."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, SmallInteger
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base


class LegacyGitHubBudget(Base):
    __tablename__ = "github_request_budget"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_github_request_budget_singleton"),
        CheckConstraint(
            "cardinality(attempt_times) <= 30",
            name="ck_github_request_budget_size",
        ),
        CheckConstraint(
            "array_position(attempt_times, NULL) IS NULL",
            name="ck_github_request_budget_timestamps",
        ),
    )

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    attempt_times: Mapped[list[datetime]] = mapped_column(ARRAY(DateTime(timezone=True)))
    blocked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
