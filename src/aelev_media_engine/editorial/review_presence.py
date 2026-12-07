from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, DraftReviewSession
from aelev_media_engine.editorial.service import DraftConflict, _authorized_draft
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Action, Principal, Resource, authorize, permits
from aelev_media_engine.security.models import Actor

_DURATION = timedelta(minutes=5)


@dataclass(frozen=True)
class ReviewPresence:
    draft_id: UUID
    editor: str
    expires_at: datetime
    mine: bool


@dataclass(frozen=True)
class ReviewSession:
    presence: ReviewPresence
    acquired: bool


async def list_review_presence(
    session: AsyncSession, principal: Principal, draft_ids: list[UUID]
) -> list[ReviewPresence]:
    if not draft_ids:
        return []
    statement = (
        select(DraftReviewSession, Actor.login)
        .join(Actor, Actor.id == DraftReviewSession.actor_id)
        .join(Draft, Draft.id == DraftReviewSession.draft_id)
        .where(
            DraftReviewSession.draft_id.in_(draft_ids),
            DraftReviewSession.expires_at > utc_now(),
        )
    )
    if not permits(principal, Action.READ_CONTENT):
        authorize(principal, Action.READ_CONTENT, Resource(principal.actor_id))
        statement = statement.where(Draft.owner_id == principal.actor_id)
    rows = (await session.execute(statement)).tuples()
    return [
        ReviewPresence(lock.draft_id, login, lock.expires_at, lock.actor_id == principal.actor_id)
        for lock, login in rows
    ]


async def start_review_session(
    session: AsyncSession, principal: Principal, draft_id: UUID, workspace_id: UUID
) -> ReviewSession:
    draft = await _authorized_draft(
        session, principal, draft_id, Action.READ_CONTENT, exclusive=True
    )
    if not permits(principal, Action.EDIT_CONTENT, Resource(draft.owner_id)):
        authorize(principal, Action.APPROVE_PUBLICATION)
    if draft.archived_at is not None:
        raise DraftConflict("Пост находится в архиве")
    now = utc_now()
    lock = await session.get(DraftReviewSession, draft_id, populate_existing=True)
    if lock is not None and lock.expires_at > now:
        mine = lock.actor_id == principal.actor_id
        if not mine or lock.workspace_id != workspace_id:
            editor = await session.get_one(Actor, lock.actor_id)
            return ReviewSession(
                ReviewPresence(draft_id, editor.login, lock.expires_at, mine), False
            )
    expires_at = now + _DURATION
    if lock is None:
        session.add(
            DraftReviewSession(
                draft_id=draft_id,
                actor_id=principal.actor_id,
                workspace_id=workspace_id,
                expires_at=expires_at,
            )
        )
    else:
        lock.actor_id = principal.actor_id
        lock.workspace_id = workspace_id
        lock.expires_at = expires_at
    return ReviewSession(ReviewPresence(draft_id, principal.login, expires_at, True), True)


async def end_review_session(
    session: AsyncSession, principal: Principal, draft_id: UUID, workspace_id: UUID
) -> None:
    # Use the same lock order for acquisition, release and draft updates.
    await _authorized_draft(session, principal, draft_id, Action.READ_CONTENT, exclusive=True)
    await session.execute(
        delete(DraftReviewSession).where(
            DraftReviewSession.draft_id == draft_id,
            DraftReviewSession.actor_id == principal.actor_id,
            DraftReviewSession.workspace_id == workspace_id,
        )
    )
