"""Подтверждение удаления источника и связанных неопубликованных постов."""

from datetime import datetime
from hashlib import sha256
from uuid import UUID

from pydantic import BaseModel, computed_field
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, DraftReviewSession
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.automatic_models import (
    AutomaticDeliveryAttempt,
    AutomaticDeliveryIntent,
)
from aelev_media_engine.publication.models import (
    ExternalPublicationPlan,
    ManualDeliveryAttempt,
    PublicationDaySlot,
    PublicationSchedule,
)
from aelev_media_engine.security.access import Action, Principal, authorize, record_audit
from aelev_media_engine.sources.models import Source, SourceRevision
from aelev_media_engine.sources.schemas import SourceKind, SourceStatus
from aelev_media_engine.sources.service import SourceConflict, _record_policy_change, get_source


class RemovalPreview(BaseModel):
    display_name: str
    unpublished: int
    archived: int
    scheduled: int
    published: int
    unconfirmed: int
    confirmation: str

    @computed_field  # type: ignore[prop-decorator]
    @property
    def message(self) -> str:
        if self.unconfirmed:
            return (
                f"Постов с неизвестным результатом отправки — {self.unconfirmed}. "
                "Сначала проверьте их в медиаплане. Затем повторите удаление."
            )
        return (
            f"Удалить источник «{self.display_name}» и все его неопубликованные материалы?\n\n"
            f"Постов к удалению — {self.unpublished}. Из них в архиве — {self.archived}, "
            f"в расписании — {self.scheduled}.\n"
            "Система удалит кандидатов и отменит оставшиеся отправки.\n"
            f"Посты, опубликованные хотя бы в одном канале, сохранятся ({self.published})."
        )


async def removal_preview(session: AsyncSession, source: Source) -> RemovalPreview:
    summary, _ = await _snapshot(session, source)
    return summary


async def _snapshot(
    session: AsyncSession, source: Source, *, lock: bool = False
) -> tuple[RemovalPreview, set[UUID]]:
    revisions = select(SourceRevision.id).where(SourceRevision.source_id == source.id)
    linked = Draft.source_revision_id.in_(revisions) & Draft.deleted_at.is_(None)
    if lock:
        # Отправка блокирует черновик до резервирования. Не ждём её под блокировкой источника.
        locked = (
            await session.scalars(
                select(Draft.id).where(linked).order_by(Draft.id).with_for_update(skip_locked=True)
            )
        ).all()
        if len(locked) != await session.scalar(
            select(func.count()).select_from(Draft).where(linked)
        ):
            raise SourceConflict("Посты источника обновляются. Повторите удаление.")
    a = AutomaticDeliveryAttempt
    m = ManualDeliveryAttempt
    published = (
        select(a.id).where(a.draft_id == Draft.id, a.state == "published").exists()
        | select(m.id).where(m.draft_id == Draft.id, m.state == "published").exists()
    )
    started = (
        select(a.id)
        .where(a.draft_id == Draft.id, a.state.in_(("reserved", "accepted", "unknown")))
        .exists()
        | select(m.id).where(m.draft_id == Draft.id, m.state == "started").exists()
    )
    rows = await session.execute(
        select(
            Draft.id,
            Draft.version,
            Draft.archived_at,
            PublicationSchedule.approval_id,
            PublicationSchedule.scheduled_at,
            published.label("published"),
            started.label("started"),
        )
        .outerjoin(PublicationSchedule, PublicationSchedule.draft_id == Draft.id)
        .where(linked)
        .order_by(Draft.id)
    )
    token = sha256(f"{source.id}:{source.policy_version}:{source.observation_number}".encode())
    remove = set()
    archived = scheduled = released = unconfirmed = 0
    for row in rows:
        token.update(str(tuple(row)).encode())
        unconfirmed += int(row.started)
        if row.published:
            released += 1
        else:
            remove.add(row.id)
            archived += int(row.archived_at is not None)
            scheduled += int(row.approval_id is not None)
    return RemovalPreview(
        display_name=source.display_name,
        unpublished=len(remove),
        archived=archived,
        scheduled=scheduled,
        published=released,
        unconfirmed=unconfirmed,
        confirmation=token.hexdigest(),
    ), remove


async def archive_source(
    session: AsyncSession,
    source_id: UUID,
    principal: Principal,
    *,
    kind: SourceKind,
    confirmation: str | None,
    now: datetime | None = None,
) -> None:
    authorize(principal, Action.MANAGE_SOURCES)
    source = await get_source(session, source_id, kind=kind, lock=True)
    if source.status == SourceStatus.ARCHIVED:
        return
    summary, remove = await _snapshot(session, source, lock=True)
    if summary.confirmation != confirmation:
        raise SourceConflict(
            "Подтвердите удаление по актуальному списку материалов. Повторите удаление."
        )
    if summary.unconfirmed:
        raise SourceConflict(summary.message)
    now = now or utc_now()
    linked = (
        select(Draft.id)
        .join(SourceRevision, Draft.source_revision_id == SourceRevision.id)
        .where(SourceRevision.source_id == source_id)
    )
    # В том числе отменяем оставшиеся языковые версии уже опубликованных постов.
    intent = AutomaticDeliveryIntent
    cancelled = await session.scalars(
        update(intent)
        .where(
            intent.draft_id.in_(linked),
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
        .where(PublicationDaySlot.draft_id.in_(linked), PublicationDaySlot.started_at.is_(None))
        .execution_options(synchronize_session=False)
    )
    if remove:
        await session.execute(
            delete(DraftReviewSession).where(DraftReviewSession.draft_id.in_(remove))
        )
        await session.execute(
            delete(ExternalPublicationPlan).where(ExternalPublicationPlan.draft_id.in_(remove))
        )
        await session.execute(
            update(Draft)
            .where(Draft.id.in_(remove))
            .values(deleted_at=now, version=Draft.version + 1)
        )
        for draft_id in remove:
            record_audit(
                session,
                actor_id=principal.actor_id,
                subject_id=draft_id,
                action="editorial.draft_deleted",
                now=now,
            )
    source.status = SourceStatus.ARCHIVED.value
    _record_policy_change(session, source, "archived", principal, now)
    await session.flush()
