from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, Language
from aelev_media_engine.editorial.service import current_original_titles, external_expires_at
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.freshness import expired_unpublished, publication_deadline
from aelev_media_engine.publication.models import PublicationApproval, PublicationSchedule
from aelev_media_engine.security.access import Action, Principal, Resource, authorize, permits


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
    session: AsyncSession, principal: Principal, *, limit: int, offset: int
) -> list[ExpiredPost]:
    statement = (
        select(Draft, PublicationSchedule)
        .join(PublicationSchedule, PublicationSchedule.draft_id == Draft.id)
        .join(PublicationApproval, PublicationApproval.id == PublicationSchedule.approval_id)
        .where(
            PublicationApproval.draft_id == Draft.id,
            PublicationApproval.draft_version == Draft.version,
            expired_unpublished(utc_now()),
        )
        .order_by(publication_deadline().desc(), Draft.id)
        .offset(offset)
        .limit(limit)
    )
    if not permits(principal, Action.READ_CONTENT):
        authorize(principal, Action.READ_CONTENT, Resource(principal.actor_id))
        statement = statement.where(Draft.owner_id == principal.actor_id)
    rows = (await session.execute(statement)).tuples().all()
    titles = await current_original_titles(session, {draft.id for draft, _ in rows})
    posts = []
    for draft, schedule in rows:
        deadline = external_expires_at(
            draft.kind, draft.published_at, requeued_at=schedule.requeued_at
        )
        if deadline is not None:
            posts.append(
                ExpiredPost(
                    draft.id,
                    titles.get(draft.id),
                    draft.source_name,
                    draft.source_url,
                    draft.language,
                    deadline,
                    schedule.approval_id,
                )
            )
    return posts
