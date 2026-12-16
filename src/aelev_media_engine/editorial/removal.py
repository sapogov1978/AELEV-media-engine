"""Удаление неопубликованных постов после проверки и блокировки черновиков."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import Select, delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, DraftReviewSession
from aelev_media_engine.publication.models import (
    ExternalPublicationPlan,
    OwnReleaseRequest,
    PublicationDaySlot,
)
from aelev_media_engine.security.access import Principal, record_audit


async def discard_locked_drafts(
    session: AsyncSession,
    principal: Principal,
    draft_ids: set[UUID],
    now: datetime,
    *,
    release_slots_for: Select[tuple[UUID]] | None = None,
) -> None:
    # При удалении источника освобождаем также места для оставшихся отправок.
    await session.execute(
        delete(PublicationDaySlot)
        .where(
            PublicationDaySlot.draft_id.in_(
                draft_ids if release_slots_for is None else release_slots_for
            ),
            PublicationDaySlot.started_at.is_(None),
        )
        .execution_options(synchronize_session=False)
    )
    if not draft_ids:
        return
    for model in (DraftReviewSession, OwnReleaseRequest, ExternalPublicationPlan):
        await session.execute(delete(model).where(model.draft_id.in_(draft_ids)))
    await session.execute(
        update(Draft)
        .where(Draft.id.in_(draft_ids))
        .values(deleted_at=now, version=Draft.version + 1)
    )
    for draft_id in draft_ids:
        record_audit(
            session,
            actor_id=principal.actor_id,
            subject_id=draft_id,
            action="editorial.draft_deleted",
            now=now,
        )
