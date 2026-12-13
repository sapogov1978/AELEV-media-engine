from collections.abc import Set
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.editorial.service import external_expires_at
from aelev_media_engine.jobs import as_utc
from aelev_media_engine.publication.approval import get_preview
from aelev_media_engine.publication.automatic_content import automatic_delivery_request
from aelev_media_engine.publication.automatic_models import AutomaticDeliveryIntent
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryAdmission
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.daily_slots import PUBLICATION_PLAN_LOCK
from aelev_media_engine.publication.delivery import require_delivery_active
from aelev_media_engine.publication.development_queue import (
    lock_development_queue,
    reserve_development_release,
)
from aelev_media_engine.publication.external_quota import (
    reserve_external_release,
)
from aelev_media_engine.publication.models import (
    DevelopmentPlatformRelease,
    ExternalPublicationPlan,
    ManualDeliveryAttempt,
    PublicationApproval,
    PublicationDaySlot,
    PublicationSchedule,
    PublicationSelection,
)
from aelev_media_engine.publication.registry import (
    ApprovalReplaced,
    ChannelExcluded,
    PublicationConflict,
    PublicationDeferred,
)
from aelev_media_engine.publication.schemas import Target
from aelev_media_engine.security.access import (
    Action,
    AuthorizationError,
    Principal,
    authorize,
    principal_for_actor,
)
from aelev_media_engine.security.models import Actor
from aelev_media_engine.worker import DeferJob

_ADMISSION_DELAY = timedelta(seconds=30)


async def _active_editor(session: AsyncSession, actor_id: UUID) -> Principal:
    actor = await session.scalar(
        select(Actor)
        .where(Actor.id == actor_id, Actor.enabled.is_(True))
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if actor is None:
        raise PublicationDeferred("Доступ согласовавшего редактора отозван")
    principal = await principal_for_actor(session, actor)
    try:
        authorize(principal, Action.APPROVE_PUBLICATION)
        authorize(principal, Action.MANAGE_PUBLICATIONS)
    except AuthorizationError:
        raise PublicationDeferred("Доступ согласовавшего редактора отозван") from None
    return principal


async def admit_automatic_delivery(
    session: AsyncSession,
    intent: AutomaticDeliveryIntent,
    *,
    attempt_id: UUID,
    now: datetime,
    automatic_adapter_keys: Set[str],
    ranked_external: bool = False,
) -> AutomaticDeliveryAdmission:
    """Проверить выпуск и занять квоту в транзакции попытки с действующей арендой."""
    try:
        await require_delivery_active(session)
    except PublicationDeferred:
        raise DeferJob(now + _ADMISSION_DELAY) from None

    approval = await session.get(PublicationApproval, intent.approval_id)
    if approval is None or approval.draft_id != intent.draft_id:
        raise PublicationConflict("Согласование запланированной публикации недействительно")
    origin = (
        await session.execute(
            select(Draft.kind, Draft.source_revision_id, PublicationSchedule.approval_id)
            .join(PublicationSchedule, PublicationSchedule.draft_id == Draft.id)
            .where(Draft.id == intent.draft_id)
        )
    ).one_or_none()
    if origin is None:
        raise PublicationConflict("Черновик автоматической отправки недоступен")
    if origin.approval_id != approval.id:
        raise ApprovalReplaced("Согласование заменено")
    principal = await _active_editor(session, approval.editor_id)
    development_sources = (
        await lock_development_queue(session, origin.source_revision_id)
        if origin.kind is MaterialKind.DEVELOPMENT
        else []
    )
    preview = await get_preview(session, principal, intent.draft_id, lock_for_release=True)
    if origin.kind is MaterialKind.DEVELOPMENT and any(
        item.destination_id == intent.destination_id and not item.included
        for item in preview.development_channels
    ):
        raise ChannelExcluded("Редактор исключил канал для этой новости")
    if (
        preview.approval is None
        or not preview.approval.current
        or preview.approval.id != approval.id
    ):
        # Удаление площадки могло отменить задачу во время ожидания блокировки.
        if (
            await session.scalar(
                select(AutomaticDeliveryIntent.cancelled_at).where(
                    AutomaticDeliveryIntent.id == intent.id
                )
            )
            is not None
        ):
            raise ApprovalReplaced("Отправка отменена")
        raise PublicationConflict("Автоматический выпуск требует действующего согласования")

    schedule = await session.get(PublicationSchedule, intent.draft_id, populate_existing=True)
    if schedule is None or schedule.approval_id != approval.id:
        raise PublicationConflict("Автоматический выпуск больше не входит в расписание")
    due = as_utc(schedule.scheduled_at) if schedule.scheduled_at is not None else None
    if (origin.kind is MaterialKind.OWN) != (due is not None):
        raise PublicationConflict("Время автоматического выпуска недействительно")
    if due is not None and due > now:
        raise DeferJob(due)

    target = (
        Target.model_validate(intent.development_target)
        if origin.kind is MaterialKind.DEVELOPMENT and intent.development_target is not None
        else next(
            (
                item
                for item in preview.approval.targets
                if item.destination_id == intent.destination_id
            ),
            None,
        )
    )
    current_target = next(
        (target for target in preview.targets if target.destination_id == intent.destination_id),
        None,
    )
    selection = await session.get(PublicationSelection, intent.draft_id)
    explicit_route = (
        selection.automatic_routes.get(str(intent.destination_id))
        if selection is not None and origin.kind is not MaterialKind.DEVELOPMENT
        else None
    )
    if (
        target is None
        or current_target is None
        or current_target.platform_id != target.platform_id
        or current_target.destination_id != target.destination_id
        or current_target.language != target.language
        or current_target.url != target.url
        or current_target.revision_id != target.revision_id
        or target.mode != "automatic"
        or (explicit_route is not None and explicit_route != str(intent.route_id))
        or target.url != intent.destination_url
    ):
        raise PublicationConflict("Автоматический маршрут не совпадает с согласованным назначением")
    route = await session.get(ControlRoute, intent.route_id, populate_existing=True)
    latest_route_id = await session.scalar(
        select(ControlRoute.id)
        .where(ControlRoute.destination_id == intent.destination_id)
        .order_by(ControlRoute.version.desc())
        .limit(1)
    )
    if (
        route is None
        or route.id != latest_route_id
        or route.qualified_at is None
        or route.destination_id != target.destination_id
        or route.destination_url != target.url
        or route.language != target.language
        or route.platform_version != current_target.platform_version
    ):
        raise PublicationConflict("Автоматический маршрут изменился или требует проверки")
    if route.adapter_key not in automatic_adapter_keys:
        raise DeferJob(now + _ADMISSION_DELAY)

    manual = await session.scalar(
        select(ManualDeliveryAttempt.id)
        .where(
            ManualDeliveryAttempt.draft_id == intent.draft_id,
            ManualDeliveryAttempt.destination_url_digest == sha256(target.url.encode()).digest(),
            ManualDeliveryAttempt.destination_url == target.url,
            ManualDeliveryAttempt.state.in_(("started", "published")),
        )
        .limit(1)
    )
    if manual is not None:
        raise PublicationConflict("По этому аккаунту уже начат или подтверждён ручной выпуск")
    localized = preview.languages[target.language]
    if localized.text is None or localized.revision_id != target.revision_id:
        raise PublicationConflict("Согласованный текст для этого аккаунта недоступен")
    variant = next(
        (
            item
            for item in preview.destination_texts
            if item.destination_id == intent.destination_id
        ),
        None,
    )
    if variant and variant.state not in {"fits", "approved"}:
        raise DeferJob(now + _ADMISSION_DELAY)
    draft = await session.get_one(Draft, intent.draft_id)

    if draft.kind is MaterialKind.EXTERNAL:
        await session.execute(select(func.pg_advisory_xact_lock(PUBLICATION_PLAN_LOCK)))
    plan = (
        await session.get(ExternalPublicationPlan, draft.id, populate_existing=True)
        if draft.kind is MaterialKind.EXTERNAL
        else None
    )
    slot = None
    if draft.kind is not MaterialKind.OWN and not (plan and plan.urgent):
        slot = await session.scalar(
            select(PublicationDaySlot)
            .where(
                PublicationDaySlot.platform_id == target.platform_id,
                PublicationDaySlot.draft_id == draft.id,
                PublicationDaySlot.started_at.is_not(None)
                | ((PublicationDaySlot.slot_at <= now) & (PublicationDaySlot.slot_until > now)),
            )
            .order_by(PublicationDaySlot.day.desc())
            .limit(1)
            .with_for_update()
        )
        if slot is None:
            if draft.kind is MaterialKind.EXTERNAL:
                expiry = external_expires_at(
                    draft.kind,
                    draft.published_at,
                    requeued_at=plan.requeued_at if plan is not None else schedule.requeued_at,
                )
                if expiry and expiry <= now:
                    raise PublicationConflict("Срок актуальности внешнего материала истёк")
            if (
                draft.kind is not MaterialKind.DEVELOPMENT
                or await session.get(DevelopmentPlatformRelease, (target.platform_id, draft.id))
                is None
            ):
                raise DeferJob(now + _ADMISSION_DELAY)
    try:
        if origin.kind is MaterialKind.EXTERNAL:
            expires_at = external_expires_at(
                draft.kind,
                draft.published_at,
                requeued_at=plan.requeued_at if plan is not None else schedule.requeued_at,
            )
            if expires_at is None or draft.published_at is None:
                raise PublicationConflict("Укажите дату исходного материала перед выпуском")
            await reserve_external_release(
                session,
                draft.id,
                published_at=draft.published_at,
                now=now,
                expires_at=expires_at,
                ranked_external=ranked_external,
            )
        elif origin.kind is MaterialKind.DEVELOPMENT:
            await reserve_development_release(
                session, principal, draft, development_sources, target.platform_id, now=now
            )
    except PublicationDeferred:
        raise DeferJob(now + _ADMISSION_DELAY) from None

    if slot is not None and slot.started_at is None:
        slot.started_at = now
    return AutomaticDeliveryAdmission(
        adapter_key=route.adapter_key,
        request=automatic_delivery_request(
            draft,
            route,
            attempt_id=attempt_id,
            title=variant.title if variant else localized.title,
            text=variant.text if variant else localized.text,
            image=preview.image,
            source=preview.source,
        ),
    )
