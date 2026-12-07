from datetime import datetime
from enum import StrEnum
from typing import NotRequired, TypedDict
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    false,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base


class CheckVerdict(StrEnum):
    PASSED = "passed"
    WARNING = "warning"
    FAILED = "failed"


class ReviewDecision(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class ReviewStage(StrEnum):
    ORIGINAL = "original"
    LOCALIZED = "localized"


class FactCheckEvidence(TypedDict):
    url: str
    acquired_at: str
    sha256: str


class FactCheckFinding(TypedDict):
    assertion: str
    verdict: CheckVerdict
    note: str
    evidence_urls: list[str]
    citation_excerpt: NotRequired[str]


_VERDICT_TYPE = Enum(
    CheckVerdict,
    values_callable=lambda enum: [item.value for item in enum],
    native_enum=False,
    length=8,
)
_DECISION_TYPE = Enum(
    ReviewDecision,
    values_callable=lambda enum: [item.value for item in enum],
    native_enum=False,
    length=8,
)
_STAGE_TYPE = Enum(
    ReviewStage,
    values_callable=lambda enum: [item.value for item in enum],
    native_enum=False,
    length=9,
)


class FactCheckReport(Base):
    __tablename__ = "editorial_fact_check_reports"
    __table_args__ = (
        ForeignKeyConstraint(
            ["draft_id", "revision_id"],
            ["editorial_draft_revisions.draft_id", "editorial_draft_revisions.id"],
            name="fk_editorial_fact_check_reports_revision",
        ),
        CheckConstraint(
            "verdict IN ('passed', 'warning', 'failed')",
            name="ck_editorial_fact_check_reports_verdict",
        ),
        CheckConstraint(
            "jsonb_typeof(findings) = 'array'", name="ck_editorial_fact_check_reports_findings"
        ),
        CheckConstraint(
            "jsonb_typeof(evidence) = 'array'", name="ck_editorial_fact_check_reports_evidence"
        ),
        Index(
            "ix_editorial_fact_check_reports_revision_created",
            "draft_id",
            "revision_id",
            "created_at",
            "id",
        ),
        Index("ix_editorial_fact_check_reports_created", "draft_id", "created_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    draft_id: Mapped[UUID]
    revision_id: Mapped[UUID]
    verdict: Mapped[CheckVerdict] = mapped_column(_VERDICT_TYPE)
    findings: Mapped[list[FactCheckFinding]] = mapped_column(JSONB)
    evidence: Mapped[list[FactCheckEvidence]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class EditorialReview(Base):
    __tablename__ = "editorial_reviews"
    __table_args__ = (
        CheckConstraint(
            "(stage = 'original' AND draft_version IS NULL) OR "
            "(stage = 'localized' AND draft_version IS NOT NULL AND draft_version > 0)",
            name="ck_editorial_reviews_draft_version",
        ),
        CheckConstraint("stage IN ('original', 'localized')", name="ck_editorial_reviews_stage"),
        CheckConstraint(
            "decision IN ('accepted', 'rejected')", name="ck_editorial_reviews_decision"
        ),
        CheckConstraint(
            "jsonb_typeof(revision_ids) = 'array' AND revision_ids <> '[]'::jsonb",
            name="ck_editorial_reviews_revision_ids",
        ),
        CheckConstraint(
            "jsonb_typeof(report_ids) = 'array'", name="ck_editorial_reviews_report_ids"
        ),
        Index(
            "ix_editorial_reviews_version_created", "draft_id", "draft_version", "created_at", "id"
        ),
        Index("ix_editorial_reviews_created", "draft_id", "created_at", "id"),
        Index("ix_editorial_reviews_stage_created", "draft_id", "stage", "created_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    draft_id: Mapped[UUID] = mapped_column(ForeignKey("editorial_drafts.id"))
    draft_version: Mapped[int | None]
    editor_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"))
    stage: Mapped[ReviewStage] = mapped_column(
        _STAGE_TYPE, server_default=ReviewStage.LOCALIZED.value
    )
    decision: Mapped[ReviewDecision] = mapped_column(_DECISION_TYPE)
    reason: Mapped[str | None] = mapped_column(Text)
    include_fact_citations: Mapped[bool] = mapped_column(server_default=true())
    confirmed_explicitly: Mapped[bool] = mapped_column(server_default=false())
    revision_ids: Mapped[list[str]] = mapped_column(JSONB)
    report_ids: Mapped[list[str]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
