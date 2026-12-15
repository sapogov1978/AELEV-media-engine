from collections.abc import Mapping, Set
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from aelev_media_engine.editorial.models import Draft, DraftRevision, MaterialKind
from aelev_media_engine.editorial.service import ensure_draft_review_available, external_expires_at
from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.pagination import ReportTotal, count_rows
from aelev_media_engine.publication.approval import get_preview
from aelev_media_engine.publication.automatic_models import (
    OCCUPIED_AUTOMATIC_STATES,
    AutomaticDeliveryAttempt,
    AutomaticDeliveryIntent,
)
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryAdapter
from aelev_media_engine.publication.models import (
    ExternalPublicationPlan,
    ManualDeliveryAttempt,
    PublicationApproval,
    PublicationSchedule,
)
from aelev_media_engine.publication.registry import PublicationConflict
from aelev_media_engine.publication.schemas import (
    PublicationPreview,
    ScheduledDestination,
    ScheduleInput,
    ScheduleView,
    Target,
)
from aelev_media_engine.security.access import Action, Principal, authorize, record_audit
from aelev_media_engine.sources.service import draft_source_removed


class ScheduleSummary(BaseModel):
    draft_id: UUID
    approval_id: UUID
    kind: MaterialKind
    title: str | None
    scheduled_at: datetime | None


async def schedule_list(
    session: AsyncSession,
    principal: Principal,
    *,
    kind: MaterialKind | None,
    search: str | None,
    limit: int,
    offset: int,
    report_total: ReportTotal | None,
) -> list[ScheduleSummary]:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    title = (
        select(DraftRevision.title)
        .where(DraftRevision.draft_id == Draft.id, DraftRevision.language == Draft.language)
        .order_by(DraftRevision.number.desc())
        .limit(1)
        .scalar_subquery()
    )
    at = func.coalesce(ExternalPublicationPlan.slot_at, PublicationSchedule.scheduled_at)
    query = (
        select(
            PublicationSchedule.draft_id,
            PublicationSchedule.approval_id,
            Draft.kind,
            title.label("title"),
            at.label("scheduled_at"),
        )
        .join(Draft, Draft.id == PublicationSchedule.draft_id)
        .outerjoin(ExternalPublicationPlan, ExternalPublicationPlan.draft_id == Draft.id)
        .where(Draft.deleted_at.is_(None), Draft.archived_at.is_(None))
    )
    if kind:
        query = query.where(Draft.kind == kind)
    if search:
        query = query.where(title.icontains(search, autoescape=True))
    if report_total:
        report_total(await count_rows(session, query))
    rows = await session.execute(
        query.order_by(Draft.created_at.desc(), Draft.id).offset(offset).limit(limit)
    )
    return [ScheduleSummary.model_validate(row) for row in rows.mappings()]


class ScheduleNotFound(LookupError):
    pass


async def _release_preview(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    *,
    mutation: bool,
    automatic_adapter_keys: Set[str],
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None,
) -> tuple[Draft, PublicationPreview]:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    preview = await get_preview(
        session,
        principal,
        draft_id,
        lock_for_release=mutation,
        automatic_adapter_keys=automatic_adapter_keys,
        automatic_adapters=automatic_adapters,
    )
    draft = await session.get(Draft, draft_id)
    assert draft is not None
    return draft, preview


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


def _destination(target: Target, attempt: ManualDeliveryAttempt) -> ScheduledDestination:
    return ScheduledDestination(
        destination_id=target.destination_id,
        platform=target.platform_name,
        language=target.language,
        url=target.url,
        state=attempt.state,
        attempt_id=attempt.id,
        publication_url=attempt.publication_url,
    )


def _matches(preview: PublicationPreview, approval_id: UUID) -> bool:
    approval = preview.approval
    return approval is not None and approval.current and approval.id == approval_id


def _scheduled_at(schedule: PublicationSchedule) -> datetime | None:
    return as_utc(schedule.scheduled_at) if schedule.scheduled_at is not None else None


async def _schedule_view(
    session: AsyncSession,
    draft: Draft,
    schedule: PublicationSchedule,
    preview: PublicationPreview,
    *,
    current: bool,
) -> ScheduleView:
    source_removed = draft.source_revision_id is not None and bool(
        await session.scalar(
            select(draft_source_removed()).select_from(Draft).where(Draft.id == draft.id)
        )
    )
    recorded = None
    if source_removed:
        recorded = set(
            await session.scalars(
                select(AutomaticDeliveryIntent.destination_id).where(
                    AutomaticDeliveryIntent.approval_id == schedule.approval_id
                )
            )
        )
    targets = await _approval_targets(session, schedule.draft_id, schedule.approval_id)
    attempts = await _attempts(session, schedule)
    manual_targets = {
        (schedule.approval_id, target.destination_id, target.url): target
        for target in targets.values()
        if target.mode == "manual"
    }
    previous_approval_ids = {
        attempt.approval_id
        for attempt in attempts.values()
        if attempt.approval_id != schedule.approval_id
    }
    if previous_approval_ids:
        previous = await session.scalars(
            select(PublicationApproval).where(
                PublicationApproval.id.in_(previous_approval_ids),
                PublicationApproval.draft_id == schedule.draft_id,
            )
        )
        for approval in previous:
            for payload in approval.targets:
                target = Target.model_validate(payload)
                if target.mode == "manual":
                    manual_targets[(approval.id, target.destination_id, target.url)] = target
    plan = await session.get(ExternalPublicationPlan, draft.id)
    return ScheduleView(
        draft_id=schedule.draft_id,
        approval_id=schedule.approval_id,
        approval_current=current,
        source_removed=source_removed,
        scheduled_at=plan.slot_at if plan is not None else _scheduled_at(schedule),
        expires_at=external_expires_at(
            draft.kind,
            draft.published_at,
            requeued_at=plan.requeued_at if plan and plan.requeued_at else schedule.requeued_at,
        ),
        destinations=[
            _destination(recorded_target, attempt)
            for attempt in attempts.values()
            if (
                recorded_target := manual_targets.get(
                    (attempt.approval_id, attempt.destination_id, attempt.destination_url)
                )
            )
            is not None
        ],
        automatic_targets=[
            target
            for target in (
                preview.targets if draft.kind is MaterialKind.DEVELOPMENT else targets.values()
            )
            if target.mode == "automatic"
            and (recorded is None or target.destination_id in recorded)
        ],
    )


async def read_schedule(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    *,
    automatic_adapter_keys: Set[str],
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None,
) -> ScheduleView:
    draft, preview = await _release_preview(
        session,
        principal,
        draft_id,
        mutation=False,
        automatic_adapter_keys=automatic_adapter_keys,
        automatic_adapters=automatic_adapters,
    )
    schedule = await _schedule(session, draft_id)
    return await _schedule_view(
        session, draft, schedule, preview, current=_matches(preview, schedule.approval_id)
    )


async def set_schedule(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    data: ScheduleInput,
    *,
    automatic_adapter_keys: Set[str],
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None,
) -> ScheduleView:
    draft, preview = await _release_preview(
        session,
        principal,
        draft_id,
        mutation=True,
        automatic_adapter_keys=automatic_adapter_keys,
        automatic_adapters=automatic_adapters,
    )
    await ensure_draft_review_available(session, principal, draft.id)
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
    schedule = await session.get(
        PublicationSchedule, draft_id, with_for_update=True, populate_existing=True
    )
    if data.expected_scheduled_at is not None and (
        schedule is None
        or schedule.approval_id != data.approval_id
        or _scheduled_at(schedule) != as_utc(data.expected_scheduled_at)
    ):
        raise PublicationConflict("Расписание изменилось. Проверьте новое время выпуска.")
    if (
        schedule is not None
        and schedule.approval_id == data.approval_id
        and _scheduled_at(schedule) == at
    ):
        return await _schedule_view(session, draft, schedule, preview, current=True)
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
    return await _schedule_view(session, draft, schedule, preview, current=True)
