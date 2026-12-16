"""Решения автоматического отбора без действий над исходными материалами."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, computed_field
from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.development_news import DevelopmentProposal
from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.editorial.selection_models import (
    EditorialCandidateDecision,
    EditorialSelection,
)
from aelev_media_engine.editorial.story_quality import StoryBrief, StoryEvidence, StoryReview
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.pagination import ReportTotal, count_rows
from aelev_media_engine.sources.editorial import reviewable_observations
from aelev_media_engine.sources.models import SourceRevision
from aelev_media_engine.sources.schemas import SourceKind

type JournalDecision = Literal["PUBLISH", "MERGE", "DIGEST", "SKIP", "recommended", "excluded"]


class ReviewEntry(StoryReview):
    @computed_field
    def total(self) -> float:
        return self.score


class QualityEntry(BaseModel):
    brief: StoryBrief
    reviews: list[ReviewEntry]
    evidence: list[StoryEvidence]
    revision_note: str | None
    versions: int


class SelectionEntry(BaseModel):
    quality: QualityEntry | None = None
    external_scores: list[float] | None = None
    source: str
    date: datetime | None
    title: str | None
    url: str | None
    decision: str
    reason: str | None
    topic: str | None = None
    result: str | None = None
    draft_id: UUID | None = None
    policy_version: int | None = None


async def selection_log(
    session: AsyncSession,
    kind: SourceKind,
    decision: JournalDecision | None,
    source: str | None,
    limit: int,
    offset: int,
    report_total: ReportTotal | None,
) -> list[SelectionEntry]:
    visible = reviewable_observations(utc_now(), kind).subquery()
    rev = SourceRevision
    base = select(
        visible.c.display_name.label("source"),
        case((visible.c.can_view, rev.title)).label("title"),
        case((visible.c.can_view, rev.url)).label("url"),
    ).join(rev, rev.id == visible.c.id)
    if source:
        base = base.where(visible.c.display_name.icontains(source, autoescape=True))
    if kind == SourceKind.DEVELOPMENT:
        p = DevelopmentProposal
        linked_post = case((p.editor_action == "MERGE", p.merge_draft_id), else_=p.draft_id)
        query = (
            base.join(p, p.source_revision_id == rev.id)
            .join(Job, Job.id == p.job_id)
            .outerjoin(Draft, (Draft.id == linked_post) & Draft.deleted_at.is_(None))
            .where(p.editor_action.is_not(None))
            .add_columns(
                p.source_date.label("date"),
                case(
                    (visible.c.can_view, p.progress.op("-")("candidate").op("-")("context"))
                ).label("quality"),
                p.editor_action.label("decision"),
                case((visible.c.can_view, p.editor_reason)).label("reason"),
                p.policy_version,
                case((p.decision.is_not(None), p.decision), else_=Job.state).label("result"),
                Draft.id.label("draft_id"),
            )
            .order_by(p.source_date.desc(), p.id)
        )
        if decision:
            query = query.where(p.editor_action == decision)
    else:
        e = EditorialSelection
        c = EditorialCandidateDecision
        selected = case((e.topic.is_not(None), "recommended"), else_="excluded")
        query = (
            base.join(e, e.revision_id == rev.id)
            .outerjoin(Draft, (Draft.id == e.draft_id) & Draft.deleted_at.is_(None))
            .outerjoin(Job, Job.id == e.preparation_job_id)
            .outerjoin(c, (c.revision_id == e.revision_id) & (c.policy_version == e.policy_version))
            .add_columns(
                e.created_at.label("date"),
                selected.label("decision"),
                case((visible.c.can_view, e.reason)).label("reason"),
                e.topic,
                e.policy_version,
                case((visible.c.can_view, e.progress["scores"])).label("external_scores"),
                case(
                    (Job.state == "dead_letter", "dead_letter"),
                    (e.progress.is_not(None), e.progress["stage"].as_string()),
                    else_=c.decision,
                ).label("result"),
                Draft.id.label("draft_id"),
            )
            .order_by(e.created_at.desc(), e.revision_id, e.policy_version.desc())
        )
        if decision:
            query = query.where(selected == decision)
    if report_total:
        report_total(await count_rows(session, query))
    rows = await session.execute(query.offset(offset).limit(limit))
    return [SelectionEntry.model_validate(row) for row in rows.mappings()]
