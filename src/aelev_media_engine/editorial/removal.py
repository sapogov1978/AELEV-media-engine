"""Удаление черновиков после проверки версии и состояния отправок."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, Select, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, DraftReviewSession
from aelev_media_engine.publication.models import (
    ExternalPublicationPlan,
    ManualDeliveryAttempt,
    OwnReleaseRequest,
    PublicationDaySlot,
)
from aelev_media_engine.security.access import Principal, record_audit


def unconfirmed_delivery() -> ColumnElement[bool]:
    from aelev_media_engine.publication.automatic_models import AutomaticDeliveryAttempt

    a = AutomaticDeliveryAttempt
    m = ManualDeliveryAttempt
    return (
        select(a.id)
        .where(a.draft_id == Draft.id, a.state.in_(("reserved", "accepted", "unknown")))
        .exists()
        | select(m.id).where(m.draft_id == Draft.id, m.state == "started").exists()
    )


async def discard_locked_drafts(
    session: AsyncSession,
    principal: Principal,
    draft_ids: set[UUID],
    now: datetime,
    *,
    cancel_pending_for: Select[tuple[UUID]] | None = None,
) -> None:
    from aelev_media_engine.publication.automatic_models import (
        AutomaticDeliveryAttempt,
        AutomaticDeliveryIntent,
    )

    # При удалении источника останавливаем и оставшиеся отправки частично выпущенных постов.
    affected = draft_ids if cancel_pending_for is None else cancel_pending_for
    intent = AutomaticDeliveryIntent
    cancelled = await session.scalars(
        update(intent)
        .where(
            intent.draft_id.in_(affected),
            intent.cancelled_at.is_(None),
            ~select(AutomaticDeliveryAttempt.id)
            .where(
                AutomaticDeliveryAttempt.intent_id == intent.id,
                AutomaticDeliveryAttempt.state != "absent",
            )
            .exists(),
        )
        .values(cancelled_at=now)
        .returning(intent.id)
        .execution_options(synchronize_session=False)
    )
    for intent_id in cancelled:
        record_audit(
            session,
            actor_id=principal.actor_id,
            subject_id=intent_id,
            action="publication.automatic_cancelled",
            now=now,
        )
    await session.execute(
        delete(PublicationDaySlot)
        .where(PublicationDaySlot.draft_id.in_(affected), PublicationDaySlot.started_at.is_(None))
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
