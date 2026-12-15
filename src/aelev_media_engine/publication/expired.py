from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, Language
from aelev_media_engine.editorial.service import current_original_titles, external_expires_at
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.pagination import ReportTotal, count_rows
from aelev_media_engine.publication.freshness import expired_unpublished, publication_deadline
from aelev_media_engine.publication.models import (
    ExternalPublicationPlan,
    PublicationApproval,
    PublicationSchedule,
)
from aelev_media_engine.security.access import Action, Principal, authorize


@dataclass(frozen=True)
class ExpiredPost:
    id: UUID
    title: str | None
    source_name: str | None
    source_url: str | None
    language: Language
    expires_at: datetime
    approval_id: UUID


async def list_expired_posts(
    session: AsyncSession,
    principal: Principal,
    *,
    limit: int,
    offset: int,
    report_total: ReportTotal | None = None,
) -> list[ExpiredPost]:
    statement = (
        select(Draft, PublicationSchedule, ExternalPublicationPlan)
        .outerjoin(PublicationSchedule, PublicationSchedule.draft_id == Draft.id)
        .outerjoin(PublicationApproval, PublicationApproval.id == PublicationSchedule.approval_id)
        .outerjoin(ExternalPublicationPlan, ExternalPublicationPlan.draft_id == Draft.id)
        .where(
            or_(
                (PublicationApproval.draft_id == Draft.id)
                & (PublicationApproval.draft_version == Draft.version),
                ExternalPublicationPlan.draft_id.is_not(None),
            ),
            Draft.archived_at.is_(None),
            Draft.deleted_at.is_(None),
            expired_unpublished(utc_now(), ranked=True),
        )
        .order_by(publication_deadline(ranked=True).desc(), Draft.id)
    )
    authorize(principal, Action.READ_CONTENT)
    if report_total:
        report_total(await count_rows(session, statement))
    rows = (await session.execute(statement.offset(offset).limit(limit))).tuples().all()
    titles = await current_original_titles(session, {draft.id for draft, _, _ in rows})
    posts = []
    for draft, schedule, plan in rows:
        approval_id = (
            plan.original_review_id if plan else schedule.approval_id if schedule else None
        )
        requeued = (
            plan.requeued_at
            if plan and plan.requeued_at
            else schedule.requeued_at
            if schedule
            else None
        )
        deadline = external_expires_at(draft.kind, draft.published_at, requeued_at=requeued)
        if deadline is not None and approval_id is not None:
            posts.append(
                ExpiredPost(
                    draft.id,
                    titles.get(draft.id),
                    draft.source_name,
                    draft.source_url,
                    draft.language,
                    deadline,
                    approval_id,
                )
            )
    return posts
