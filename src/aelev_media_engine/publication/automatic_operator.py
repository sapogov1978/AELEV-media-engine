from collections.abc import Sequence
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import case, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.editorial.service import DraftNotFound, _authorized_draft
from aelev_media_engine.job_models import JobState
from aelev_media_engine.publication.approval import get_preview
from aelev_media_engine.publication.automatic_models import (
    AutomaticDeliveryAttempt,
    AutomaticDeliveryIntent,
)
from aelev_media_engine.publication.automatic_worker import (
    AutomaticDeliveryStatus,
    cancel_automatic_delivery,
    enqueue_automatic_reconciliation,
    get_automatic_delivery_status,
)
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.models import PublicationApproval, PublicationSchedule
from aelev_media_engine.publication.registry import PublicationConflict
from aelev_media_engine.publication.schedule import ScheduleNotFound
from aelev_media_engine.publication.schemas import Target
from aelev_media_engine.security.access import Action, Principal, authorize


class AutomaticDeliveryEntry(AutomaticDeliveryStatus):
    draft_id: UUID
    approval_id: UUID
    destination_id: UUID
    route_id: UUID
    destination_url: str
    scheduled_at: datetime | None

    @property
    def awaits_reconciliation(self) -> bool:
        return self.cancelled_at is None and (
            self.attempt_state in {"accepted", "unknown"}
            or (
                self.attempt_state == "reserved"
                and self.job_state not in {JobState.QUEUED, JobState.RUNNING}
            )
        )

    @property
    def accepts_publication_link(self) -> bool:
        return self.attempt_state == "unknown" and self.provider_reference is None


async def automatic_attempt_adapters(
    session: AsyncSession, entries: Sequence[AutomaticDeliveryEntry]
) -> dict[UUID, str]:
    attempt_ids = {entry.attempt_id for entry in entries if entry.awaits_reconciliation}
    if not attempt_ids:
        return {}
    rows = await session.execute(
        select(AutomaticDeliveryAttempt.id, AutomaticDeliveryAttempt.adapter_key).where(
            AutomaticDeliveryAttempt.id.in_(attempt_ids)
        )
    )
    return dict(rows.tuples().all())


async def _check_draft(session: AsyncSession, principal: Principal, draft_id: UUID) -> None:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    if await session.get(Draft, draft_id) is None:
        raise DraftNotFound("Черновик не найден")


async def _entry(
    session: AsyncSession,
    intent: AutomaticDeliveryIntent,
    schedule: PublicationSchedule | None = None,
) -> AutomaticDeliveryEntry:
    if schedule is None:
        schedule = await session.get(PublicationSchedule, intent.draft_id, populate_existing=True)
    scheduled_at = (
        schedule.scheduled_at
        if schedule is not None and schedule.approval_id == intent.approval_id
        else intent.scheduled_at
    )
    status = await get_automatic_delivery_status(session, intent.id)
    return AutomaticDeliveryEntry(
        **status.model_dump(),
        draft_id=intent.draft_id,
        approval_id=intent.approval_id,
        destination_id=intent.destination_id,
        route_id=intent.route_id,
        destination_url=intent.destination_url,
        scheduled_at=scheduled_at,
    )


async def list_automatic_deliveries(
    session: AsyncSession, principal: Principal, draft_id: UUID
) -> list[AutomaticDeliveryEntry]:
    await _check_draft(session, principal, draft_id)
    scheduled_at = case(
        (
            AutomaticDeliveryIntent.approval_id == PublicationSchedule.approval_id,
            PublicationSchedule.scheduled_at,
        ),
        else_=AutomaticDeliveryIntent.scheduled_at,
    )
    rows = await session.execute(
        select(AutomaticDeliveryIntent, PublicationSchedule)
        .join(PublicationSchedule, PublicationSchedule.draft_id == AutomaticDeliveryIntent.draft_id)
        .where(AutomaticDeliveryIntent.draft_id == draft_id)
        .order_by(
            scheduled_at.nulls_last(),
            AutomaticDeliveryIntent.destination_url,
            AutomaticDeliveryIntent.id,
        )
        .execution_options(populate_existing=True)
    )
    return [await _entry(session, intent, schedule) for intent, schedule in rows.tuples()]


async def load_automatic_intent(
    session: AsyncSession, principal: Principal, draft_id: UUID, intent_id: UUID
) -> AutomaticDeliveryIntent:
    await _check_draft(session, principal, draft_id)
    rows = await session.scalars(
        select(AutomaticDeliveryIntent).where(
            AutomaticDeliveryIntent.id == intent_id, AutomaticDeliveryIntent.draft_id == draft_id
        )
    )
    intent = rows.one_or_none()
    if intent is None:
        raise PublicationConflict("Автоматическая отправка этого поста не найдена")
    return intent


async def reconcile_automatic_delivery(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    intent_id: UUID,
    *,
    adapter_keys: frozenset[str],
    publication_url: str | None = None,
    evidence_adapter_keys: frozenset[str] = frozenset(),
) -> AutomaticDeliveryEntry:
    # Не удерживаем блокировок черновика и отправки перед блокировкой задания.
    intent = await load_automatic_intent(session, principal, draft_id, intent_id)
    await enqueue_automatic_reconciliation(
        session,
        intent.id,
        adapter_keys=adapter_keys,
        publication_url=publication_url,
        actor_id=principal.actor_id,
        evidence_adapter_keys=evidence_adapter_keys,
    )
    return await _entry(session, intent)


async def cancel_bound_automatic_delivery(
    session: AsyncSession, principal: Principal, draft_id: UUID, intent_id: UUID
) -> AutomaticDeliveryEntry:
    intent = await load_automatic_intent(session, principal, draft_id, intent_id)
    await cancel_automatic_delivery(session, intent.id, actor_id=principal.actor_id)
    return await _entry(session, intent)


async def ensure_automatic_intent(
    session: AsyncSession,
    schedule: PublicationSchedule,
    target: Target,
    *,
    development: bool = False,
) -> AutomaticDeliveryIntent:
    """Зарегистрировать назначение по согласованию, удерживая блокировку черновика."""
    if target.mode != "automatic" or target.route_id is None or target.route_version is None:
        raise PublicationConflict("Для аккаунта нет согласованного автоматического маршрута")
    statement = (
        insert(AutomaticDeliveryIntent)
        .values(
            id=uuid4(),
            draft_id=schedule.draft_id,
            approval_id=schedule.approval_id,
            destination_id=target.destination_id,
            route_id=target.route_id,
            destination_url=target.url,
            scheduled_at=schedule.scheduled_at,
            development_target=target.model_dump(mode="json") if development else None,
        )
        .on_conflict_do_nothing(constraint="uq_automatic_intent_target")
    )
    await session.execute(statement)
    rows = await session.scalars(
        select(AutomaticDeliveryIntent)
        .where(
            AutomaticDeliveryIntent.approval_id == schedule.approval_id,
            AutomaticDeliveryIntent.destination_id == target.destination_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    intent = rows.one()
    if intent.draft_id != schedule.draft_id or intent.destination_url != target.url:
        raise PublicationConflict("Запись автоматической отправки относится к другому назначению")
    if intent.route_id != target.route_id and intent.cancelled_at is None:
        attempt = await session.scalar(
            select(AutomaticDeliveryAttempt.id).where(
                AutomaticDeliveryAttempt.intent_id == intent.id
            )
        )
        if attempt is None:
            intent.route_id = target.route_id
            if development:
                intent.development_target = target.model_dump(mode="json")
    return intent


async def cancel_scheduled_automatic_destination(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    destination_id: UUID,
    *,
    expected_approval_id: UUID | None = None,
) -> AutomaticDeliveryEntry:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    draft = await _authorized_draft(session, principal, draft_id, Action.MANAGE_PUBLICATIONS)
    schedule = await session.get(PublicationSchedule, draft_id, populate_existing=True)
    if schedule is None:
        raise ScheduleNotFound("Для поста ещё не задано время выпуска")
    if expected_approval_id is not None and schedule.approval_id != expected_approval_id:
        raise PublicationConflict("Согласование изменилось. Откройте отправку снова.")
    approval = await session.get(PublicationApproval, schedule.approval_id)
    if approval is None or approval.draft_id != draft_id:
        raise PublicationConflict("Согласование этого поста недоступно")
    intent = await session.scalar(
        select(AutomaticDeliveryIntent).where(
            AutomaticDeliveryIntent.approval_id == schedule.approval_id,
            AutomaticDeliveryIntent.destination_id == destination_id,
        )
    )
    if intent is None:
        if draft.kind is MaterialKind.DEVELOPMENT:
            key = await session.scalar(
                select(ControlRoute.adapter_key)
                .where(ControlRoute.destination_id == destination_id)
                .order_by(ControlRoute.version.desc())
                .limit(1)
            )
            preview = await get_preview(
                session, principal, draft_id, automatic_adapter_keys={key} if key else set()
            )
            targets = preview.targets
        else:
            targets = [Target.model_validate(item) for item in approval.targets]
        target = next((item for item in targets if item.destination_id == destination_id), None)
        if target is None:
            raise PublicationConflict("Этот аккаунт отсутствует в согласованном выпуске")
        intent = await ensure_automatic_intent(
            session, schedule, target, development=draft.kind is MaterialKind.DEVELOPMENT
        )
    await cancel_automatic_delivery(session, intent.id, actor_id=principal.actor_id)
    return await _entry(session, intent)
