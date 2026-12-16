from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base


class EditorialSelection(Base):
    __tablename__ = "editorial_selections"
    __table_args__ = (
        CheckConstraint(
            "policy_version > 0 AND length(reason) BETWEEN 1 AND 300",
            name="ck_editorial_selections_result",
        ),
    )

    revision_id: Mapped[UUID] = mapped_column(ForeignKey("source_revisions.id"), primary_key=True)
    policy_version: Mapped[int] = mapped_column(primary_key=True)
    topic: Mapped[str | None] = mapped_column(String(160))
    reason: Mapped[str] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    progress: Mapped[dict[str, object] | None] = mapped_column(JSONB(none_as_null=True))
    preparation_job_id: Mapped[UUID | None] = mapped_column(ForeignKey("jobs.id"))
    draft_id: Mapped[UUID | None] = mapped_column(ForeignKey("editorial_drafts.id"))


type CandidateDecision = Literal["accepted", "rejected"]


class EditorialCandidateDecision(Base):
    __tablename__ = "editorial_candidate_decisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ("revision_id", "policy_version"),
            ("editorial_selections.revision_id", "editorial_selections.policy_version"),
            name="fk_candidate_decision_selection",
        ),
        CheckConstraint("decision IN ('accepted', 'rejected')", name="ck_candidate_decision_value"),
    )

    revision_id: Mapped[UUID] = mapped_column(primary_key=True)
    policy_version: Mapped[int] = mapped_column(primary_key=True)
    decision: Mapped[CandidateDecision] = mapped_column(String(8))
    editor_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"))
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
