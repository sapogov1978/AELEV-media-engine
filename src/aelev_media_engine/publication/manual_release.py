from datetime import datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.editorial.service import _authorized_draft, external_expires_at
from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.publication.approval import get_preview
from aelev_media_engine.publication.automatic_models import (
    OCCUPIED_AUTOMATIC_STATES,
    AutomaticDeliveryAttempt,
    AutomaticDeliveryIntent,
)
from aelev_media_engine.publication.delivery import manual_material, require_delivery_active
from aelev_media_engine.publication.development_queue import (
    DEFAULT_DEVELOPMENT_TAG,
    lock_development_queue,
    reserve_development_release,
)
from aelev_media_engine.publication.external_quota import reserve_external_release
from aelev_media_engine.publication.models import (
    ManualDeliveryAttempt,
    ManualDeliveryState,
    PublicationApproval,
    PublicationSchedule,
)
from aelev_media_engine.publication.registry import PublicationConflict
from aelev_media_engine.publication.schemas import (
    ManualRelease,
    ManualResult,
    PublicationPreview,
    ScheduledDestination,
    ScheduleInput,
    ScheduleView,
    Target,
)
from aelev_media_engine.security.access import Action, Principal, authorize, record_audit


class ScheduleNotFound(LookupError):
    pass


async def _release_preview(
    session: AsyncSession, principal: Principal, draft_id: UUID, *, mutation: bool
) -> tuple[Draft, PublicationPreview]:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    preview = await get_preview(session, principal, draft_id, lock_for_release=mutation)
    draft = await session.get(Draft, draft_id)
    assert draft is not None
    return draft, preview


async def _lock_result_draft(session: AsyncSession, principal: Principal, draft_id: UUID) -> None:
    await _authorized_draft(session, principal, draft_id, Action.MANAGE_PUBLICATIONS)


async def _schedule(session: AsyncSession, draft_id: UUID) -> PublicationSchedule:
    schedule = await session.get(PublicationSchedule, draft_id)
    if schedule is None:
        raise ScheduleNotFound("Для поста ещё не задано время выпуска")
    return schedule


async def _approval_targets(
    session: AsyncSession, draft_id: UUID, approval_id: UUID
) -> dict[UUID, Target]:
    approval = await session.get(PublicationApproval, approval_id)
    if approval is None or approval.draft_id != draft_id:
        raise PublicationConflict("Согласование этого поста недоступно")
    targets = [Target.model_validate(item) for item in approval.targets]
    return {target.destination_id: target for target in targets}


def _target(targets: dict[UUID, Target], destination_id: UUID) -> Target:
    target = targets.get(destination_id)
    if target is None or target.mode != "manual":
        raise PublicationConflict("Этот аккаунт отсутствует в согласованном выпуске")
    return target


async def _attempts(
    session: AsyncSession, schedule: PublicationSchedule
) -> dict[tuple[UUID, str], ManualDeliveryAttempt]:
    successor = aliased(ManualDeliveryAttempt)
    attempts = await session.scalars(
        select(ManualDeliveryAttempt).where(
            ManualDeliveryAttempt.draft_id == schedule.draft_id,
            or_(
                ManualDeliveryAttempt.approval_id == schedule.approval_id,
                ManualDeliveryAttempt.state.in_(("started", "published")),
            ),
            ~select(successor.id)
            .where(successor.retry_from_id == ManualDeliveryAttempt.id)
            .exists(),
        )
    )
    by_target = {}
    for attempt in attempts:
        key = (attempt.destination_id, attempt.destination_url)
        if attempt.state in ("started", "published") or key not in by_target:
            by_target[key] = attempt
    return by_target


def _destination(target: Target, attempt: ManualDeliveryAttempt | None) -> ScheduledDestination:
    return ScheduledDestination(
        destination_id=target.destination_id,
        platform=target.platform_name,
        language=target.language,
        url=target.url,
        state="pending" if attempt is None else attempt.state,
        attempt_id=None if attempt is None else attempt.id,
        publication_url=None if attempt is None else attempt.publication_url,
    )


def _matches(preview: PublicationPreview, approval_id: UUID) -> bool:
    approval = preview.approval
    return approval is not None and approval.current and approval.id == approval_id


def _scheduled_at(schedule: PublicationSchedule) -> datetime | None:
    return as_utc(schedule.scheduled_at) if schedule.scheduled_at is not None else None


async def _schedule_view(
    session: AsyncSession, draft: Draft, schedule: PublicationSchedule, *, current: bool
) -> ScheduleView:
    targets = await _approval_targets(session, schedule.draft_id, schedule.approval_id)
    attempts = await _attempts(session, schedule)
    return ScheduleView(
        draft_id=schedule.draft_id,
        approval_id=schedule.approval_id,
        approval_current=current,
        scheduled_at=_scheduled_at(schedule),
        expires_at=external_expires_at(draft.kind, draft.published_at),
        destinations=[
            _destination(target, attempts.get((target.destination_id, target.url)))
            for target in targets.values()
            if target.mode == "manual"
        ],
        automatic_targets=[target for target in targets.values() if target.mode == "automatic"],
    )


async def read_schedule(
    session: AsyncSession, principal: Principal, draft_id: UUID
) -> ScheduleView:
    draft, preview = await _release_preview(session, principal, draft_id, mutation=False)
    schedule = await _schedule(session, draft_id)
    return await _schedule_view(
        session, draft, schedule, current=_matches(preview, schedule.approval_id)
    )


async def set_schedule(
    session: AsyncSession, principal: Principal, draft_id: UUID, data: ScheduleInput
) -> ScheduleView:
    draft, preview = await _release_preview(session, principal, draft_id, mutation=True)
    if not _matches(preview, data.approval_id):
        raise PublicationConflict("Выберите действующее согласование поста")
    at = as_utc(data.scheduled_at) if data.scheduled_at is not None else None
    if draft.kind is not MaterialKind.OWN:
        if draft.published_at is None:
            raise PublicationConflict("Укажите дату исходного материала перед выпуском")
        if at is not None:
            raise PublicationConflict("У материалов суточной очереди нет индивидуального времени")
    elif at is None:
        raise PublicationConflict("Укажите время выпуска собственного поста")
    schedule = await session.get(PublicationSchedule, draft_id)
    if (
        schedule is not None
        and schedule.approval_id == data.approval_id
        and _scheduled_at(schedule) == at
    ):
        return await _schedule_view(session, draft, schedule, current=True)
    if schedule is None:
        schedule = PublicationSchedule(
            draft_id=draft_id, approval_id=data.approval_id, scheduled_at=at
        )
        session.add(schedule)
    else:
        attempts = await _attempts(session, schedule)
        automatic = await session.execute(
            select(AutomaticDeliveryAttempt.state, AutomaticDeliveryIntent.approval_id)
            .join(
                AutomaticDeliveryIntent,
                AutomaticDeliveryIntent.id == AutomaticDeliveryAttempt.intent_id,
            )
            .where(
                AutomaticDeliveryAttempt.draft_id == draft_id,
                AutomaticDeliveryAttempt.state.in_(OCCUPIED_AUTOMATIC_STATES),
            )
            .distinct()
        )
        automatic_attempts = automatic.all()
        current_states = {
            state
            for state, approval_id in automatic_attempts
            if approval_id == schedule.approval_id
        }
        same_approval = schedule.approval_id == data.approval_id
        if any(attempt.state == "started" for attempt in attempts.values()):
            raise PublicationConflict("Сначала укажите результат начатой отправки")
        if any(state == "reserved" for state, _ in automatic_attempts) or (
            same_approval and current_states.intersection({"accepted", "unknown"})
        ):
            raise PublicationConflict("Сначала дождитесь сверки начатой автоматической отправки")
        if same_approval and (
            "published" in current_states
            or any(
                attempt.state == "published" and attempt.approval_id == schedule.approval_id
                for attempt in attempts.values()
            )
        ):
            raise PublicationConflict("Выпуск по этому расписанию уже начался")
        schedule.approval_id = data.approval_id
        schedule.scheduled_at = at
    record_audit(
        session,
        actor_id=principal.actor_id,
        subject_id=draft_id,
        action="publication.scheduled",
        now=utc_now(),
    )
    await session.flush()
    return await _schedule_view(session, draft, schedule, current=True)


async def start_manual_release(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    destination_id: UUID,
    *,
    retry_from_id: UUID | None = None,
) -> ManualRelease:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    await require_delivery_active(session)
    origin = (
        await session.execute(
            select(Draft.kind, Draft.source_revision_id).where(Draft.id == draft_id)
        )
    ).one_or_none()
    development_sources = (
        await lock_development_queue(session, origin.source_revision_id)
        if origin is not None and origin.kind is MaterialKind.DEVELOPMENT
        else []
    )
    draft, preview = await _release_preview(session, principal, draft_id, mutation=True)
    schedule = await _schedule(session, draft_id)
    at = _scheduled_at(schedule)
    if at is not None and at > utc_now():
        raise PublicationConflict("Запланированное время публикации ещё не наступило")
    if preview.blocker == "expired":
        raise PublicationConflict("Срок актуальности внешнего материала истёк")
    if not _matches(preview, schedule.approval_id):
        raise PublicationConflict("Согласуйте актуальный пост и обновите его расписание")
    material = manual_material(preview, destination_id, source_url=draft.source_url)
    attempts = await _attempts(session, schedule)
    attempt = attempts.get((destination_id, material.destination_url))
    source_attribution: Literal["link", "forward"] | None = None
    editorial_tag = DEFAULT_DEVELOPMENT_TAG if draft.kind is MaterialKind.DEVELOPMENT else None
    if draft.kind is MaterialKind.EXTERNAL:
        source_attribution = "forward" if draft.attribution == "forward" else "link"
    if (
        attempt is not None
        and attempt.state == "started"
        and attempt.started_by == principal.actor_id
        and attempt.approval_id == schedule.approval_id
        and attempt.retry_from_id == retry_from_id
    ):
        return ManualRelease(
            attempt_id=attempt.id,
            publication=material,
            source_attribution=source_attribution,
            editorial_tag=editorial_tag,
        )
    if retry_from_id is None:
        if attempt is not None:
            raise PublicationConflict("Для этого аккаунта уже есть попытка выпуска")
    elif attempt is None or attempt.state != "absent" or attempt.id != retry_from_id:
        raise PublicationConflict("Для повтора подтвердите отсутствие поста по последней попытке")
    destination_digest = sha256(material.destination_url.encode()).digest()
    manual = await session.scalar(
        select(ManualDeliveryAttempt.id)
        .where(
            ManualDeliveryAttempt.draft_id == draft_id,
            ManualDeliveryAttempt.destination_url_digest == destination_digest,
            ManualDeliveryAttempt.destination_url == material.destination_url,
            ManualDeliveryAttempt.state.in_(("started", "published")),
        )
        .limit(1)
    )
    if manual is not None:
        raise PublicationConflict("По этому адресу уже начат или подтверждён ручной выпуск")
    automatic = await session.scalar(
        select(AutomaticDeliveryAttempt.id)
        .where(
            AutomaticDeliveryAttempt.draft_id == draft_id,
            AutomaticDeliveryAttempt.destination_url_digest == destination_digest,
            AutomaticDeliveryAttempt.destination_url == material.destination_url,
            AutomaticDeliveryAttempt.state.in_(OCCUPIED_AUTOMATIC_STATES),
        )
        .limit(1)
    )
    if automatic is not None:
        raise PublicationConflict(
            "По этому аккаунту уже начат или подтверждён автоматический выпуск"
        )
    now = utc_now()
    if draft.kind is MaterialKind.EXTERNAL:
        expires_at = external_expires_at(draft.kind, draft.published_at)
        if expires_at is None or draft.published_at is None:
            raise PublicationConflict("Укажите дату исходного материала перед выпуском")
        now = await reserve_external_release(
            session, draft.id, published_at=draft.published_at, expires_at=expires_at
        )
    elif draft.kind is MaterialKind.DEVELOPMENT:
        now = await reserve_development_release(session, principal, draft, development_sources)
    attempt = ManualDeliveryAttempt(
        id=uuid4(),
        draft_id=draft_id,
        approval_id=schedule.approval_id,
        destination_id=destination_id,
        destination_url=material.destination_url,
        destination_url_digest=destination_digest,
        state="started",
        started_by=principal.actor_id,
        started_at=now,
        retry_from_id=retry_from_id,
    )
    session.add(attempt)
    record_audit(
        session,
        actor_id=principal.actor_id,
        subject_id=attempt.id,
        action="publication.manual_started"
        if retry_from_id is None
        else "publication.manual_retried",
        now=now,
    )
    return ManualRelease(
        attempt_id=attempt.id,
        publication=material,
        source_attribution=source_attribution,
        editorial_tag=editorial_tag,
    )


async def record_manual_result(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    destination_id: UUID,
    data: ManualResult,
) -> ScheduledDestination:
    await _lock_result_draft(session, principal, draft_id)
    attempt = await session.get(ManualDeliveryAttempt, data.attempt_id)
    if (
        attempt is None
        or attempt.draft_id != draft_id
        or attempt.destination_id != destination_id
        or attempt.started_at is None
    ):
        raise PublicationConflict("По этому аккаунту нет такой начатой отправки")
    target = _target(
        await _approval_targets(session, draft_id, attempt.approval_id), destination_id
    )
    if target.url != attempt.destination_url:
        raise PublicationConflict("Адрес аккаунта в попытке не совпадает с согласованием")
    state: ManualDeliveryState = "published" if data.outcome == "published" else "absent"
    if attempt.state == "started":
        attempt.state = state
        attempt.publication_url = data.publication_url
        record_audit(
            session,
            actor_id=principal.actor_id,
            subject_id=attempt.id,
            action="publication.manual_published"
            if state == "published"
            else "publication.manual_absence_confirmed",
            now=utc_now(),
        )
    elif attempt.state != state or attempt.publication_url != data.publication_url:
        raise PublicationConflict("Результат этой отправки уже зафиксирован")
    return _destination(target, attempt)


async def cancel_manual_release(
    session: AsyncSession, principal: Principal, draft_id: UUID, destination_id: UUID
) -> None:
    await _lock_result_draft(session, principal, draft_id)
    schedule = await _schedule(session, draft_id)
    target = _target(
        await _approval_targets(session, draft_id, schedule.approval_id), destination_id
    )
    attempts = await _attempts(session, schedule)
    existing = attempts.get((destination_id, target.url))
    if existing is not None:
        if existing.state == "cancelled":
            return
        if existing.state == "started":
            raise PublicationConflict("Укажите результат уже начатой отправки")
        raise PublicationConflict("Результат этой отправки уже зафиксирован")
    attempt_id = uuid4()
    session.add(
        ManualDeliveryAttempt(
            id=attempt_id,
            draft_id=draft_id,
            approval_id=schedule.approval_id,
            destination_id=destination_id,
            destination_url=target.url,
            destination_url_digest=sha256(target.url.encode()).digest(),
            state="cancelled",
        )
    )
    record_audit(
        session,
        actor_id=principal.actor_id,
        subject_id=attempt_id,
        action="publication.manual_cancelled",
        now=utc_now(),
    )
