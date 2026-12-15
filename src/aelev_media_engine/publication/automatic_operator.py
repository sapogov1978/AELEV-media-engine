from collections.abc import Mapping, Sequence
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import Select, String, case, cast, func, select, update
from sqlalchemy.dialects.postgresql import array, insert
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.editorial.service import DraftNotFound, _authorized_draft
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.approval import get_preview
from aelev_media_engine.publication.automatic_models import (
    AutomaticDeliveryAttempt,
    AutomaticDeliveryIntent,
)
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryAdapter
from aelev_media_engine.publication.automatic_worker import (
    AUTOMATIC_DELIVERY_KIND,
    AutomaticDeliveryStatus,
    cancel_automatic_delivery,
    enqueue_automatic_reconciliation,
    get_automatic_delivery_status,
    record_editor_confirmation,
)
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.models import (
    Destination,
    PublicationApproval,
    PublicationSchedule,
)
from aelev_media_engine.publication.registry import PublicationConflict
from aelev_media_engine.publication.schedule import ScheduleNotFound
from aelev_media_engine.publication.schemas import Target
from aelev_media_engine.security.access import Action, Principal, authorize, record_audit


def _waiting_for_retry(platform_id: UUID | None = None) -> Select[tuple[UUID]]:
    query = (
        select(Job.id)
        .join(
            AutomaticDeliveryIntent,
            Job.payload["intent_id"].as_string() == cast(AutomaticDeliveryIntent.id, String),
        )
        .join(
            AutomaticDeliveryAttempt,
            AutomaticDeliveryAttempt.intent_id == AutomaticDeliveryIntent.id,
        )
        .join(Draft, Draft.id == AutomaticDeliveryIntent.draft_id)
        .join(Destination, Destination.id == AutomaticDeliveryIntent.destination_id)
        .join(PublicationSchedule, PublicationSchedule.draft_id == AutomaticDeliveryIntent.draft_id)
        .where(
            Job.kind == AUTOMATIC_DELIVERY_KIND,
            Draft.deleted_at.is_(None),
            Job.state == JobState.QUEUED,
            Job.payload["publication_url"].as_string().is_(None),
            ~Draft.excluded_development_channels.contains(array([Destination.id])),
            AutomaticDeliveryAttempt.state == "absent",
            AutomaticDeliveryAttempt.rejection.is_not(None),
            AutomaticDeliveryAttempt.rejection != "invalid_post",
            AutomaticDeliveryAttempt.retry_not_before.is_(None)
            | (AutomaticDeliveryAttempt.retry_not_before <= utc_now()),
            AutomaticDeliveryIntent.cancelled_at.is_(None),
            PublicationSchedule.approval_id == AutomaticDeliveryIntent.approval_id,
        )
    )
    return query.where(Destination.platform_id == platform_id) if platform_id else query


async def retryable_intents(session: AsyncSession, draft_id: UUID) -> set[UUID]:
    jobs = (
        _waiting_for_retry()
        .where(AutomaticDeliveryIntent.draft_id == draft_id, Job.available_at > utc_now())
        .with_only_columns(AutomaticDeliveryIntent.id, maintain_column_froms=True)
    )
    return set(await session.scalars(jobs))


async def retry_one_delivery(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    intent_id: UUID,
    *,
    attempt_id: UUID,
    send_number: int,
) -> None:
    await _check_draft(session, principal, draft_id)
    now = utc_now()
    eligible = _waiting_for_retry().where(
        AutomaticDeliveryIntent.draft_id == draft_id,
        AutomaticDeliveryIntent.id == intent_id,
        AutomaticDeliveryAttempt.id == attempt_id,
        AutomaticDeliveryAttempt.send_number == send_number,
    )
    updated = await session.scalar(
        update(Job)
        .where(Job.id.in_(eligible), Job.state == JobState.QUEUED, Job.available_at > now)
        .values(available_at=now, updated_at=now)
        .returning(Job.id)
        .execution_options(synchronize_session=False)
    )
    if updated is None:
        raise PublicationConflict("Повтор недоступен. Обновите сведения об отправке.")
    record_audit(
        session,
        actor_id=principal.actor_id,
        subject_id=intent_id,
        action="publication.delivery_resumed",
        now=now,
    )


async def pending_retry_count(session: AsyncSession, platform_id: UUID) -> int:
    return (
        await session.scalar(
            select(func.count()).select_from(_waiting_for_retry(platform_id).subquery())
        )
        or 0
    )


async def retry_rejected_deliveries(
    session: AsyncSession, principal: Principal, platform_id: UUID
) -> int:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    now = utc_now()
    jobs = await session.scalars(
        update(Job)
        .where(
            Job.id.in_(_waiting_for_retry(platform_id)),
            Job.state == JobState.QUEUED,
            Job.available_at > now,
        )
        .values(available_at=now, updated_at=now)
        .returning(Job.id)
        .execution_options(synchronize_session=False)
    )
    count = len(jobs.all())
    if count:
        record_audit(
            session,
            actor_id=principal.actor_id,
            subject_id=platform_id,
            action="publication.rejected_resumed",
            now=now,
        )
    return count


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
    draft = await session.get(Draft, draft_id)
    if draft is None or draft.deleted_at is not None:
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


async def confirm_automatic_delivery(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    intent_id: UUID,
    *,
    attempt_id: UUID,
    send_number: int,
    adapters: Mapping[str, AutomaticDeliveryAdapter],
) -> AutomaticDeliveryEntry:
    intent = await load_automatic_intent(session, principal, draft_id, intent_id)
    await record_editor_confirmation(
        session,
        intent.id,
        attempt_id=attempt_id,
        send_number=send_number,
        adapters=adapters,
        actor_id=principal.actor_id,
    )
    return await _entry(session, intent)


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
            select(AutomaticDeliveryAttempt).where(AutomaticDeliveryAttempt.intent_id == intent.id)
        )
        if attempt is not None:
            route = await session.get_one(ControlRoute, target.route_id)
            previous = await session.get_one(ControlRoute, intent.route_id)
            snapshot = attempt.request_snapshot
            if (
                attempt.state != "absent"
                or attempt.rejection in (None, "invalid_post")
                or route.qualified_at is None
                or route.adapter_key != previous.adapter_key
                or route.adapter_key != attempt.adapter_key
                or previous.destination_id != route.destination_id
                or previous.destination_url != route.destination_url
                or previous.language != route.language
                or route.destination_id != target.destination_id
                or route.destination_url != target.url
                or route.language != target.language
                or snapshot.get("route_id") != str(previous.id)
                or snapshot.get("credential_ref") != previous.credential_ref
            ):
                return intent
            attempt.request_snapshot = {
                **snapshot,
                "route_id": str(route.id),
                "credential_ref": route.credential_ref,
            }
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
