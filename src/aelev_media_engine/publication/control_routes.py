import json
import re
from collections.abc import Set
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.publication.control_route_models import (
    ControlApproval,
    ControlAttempt,
    ControlAttemptState,
    ControlRoute,
)
from aelev_media_engine.publication.control_route_schemas import (
    ControlApprovalInput,
    ControlApprovalView,
    ControlRouteView,
)
from aelev_media_engine.publication.control_transport import (
    ControlDeliveryRequest,
    ControlObservation,
)
from aelev_media_engine.publication.delivery import require_delivery_active
from aelev_media_engine.publication.models import Destination, Platform
from aelev_media_engine.publication.registry import PlatformNotFound, PublicationConflict
from aelev_media_engine.security.access import (
    Action,
    AuthorizationError,
    Principal,
    authorize,
    principal_for_actor,
    record_audit,
)
from aelev_media_engine.security.models import Actor

_ADAPTER_KEY = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
_CREDENTIAL_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}")
_REJECTIONS = {
    "invalid_post": "Площадка отклонила содержание запроса. Проверьте текст контрольного поста.",
    "authentication": "Площадка отклонила данные входа (HTTP 401). Подключите аккаунт заново.",
    "payment_required": "Площадка требует оплаты (HTTP 402). Проверьте баланс API.",
    "permission": "Площадка запретила отправку (HTTP 403). Проверьте права приложения и аккаунта.",
    "credential_unavailable": "Отправка не началась. Проверьте подключение аккаунта.",
}


@dataclass(frozen=True, slots=True)
class ControlAttemptReservation:
    adapter_key: str
    request: ControlDeliveryRequest
    state: ControlAttemptState
    provider_reference: str | None


def _digest(*values: object) -> str:
    return sha256(json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def _route_token(route: ControlRoute) -> str:
    return _digest(
        str(route.id),
        str(route.destination_id),
        route.version,
        route.platform_version,
        route.destination_url,
        route.language,
        route.adapter_key,
        route.credential_ref,
    )


def _content_digest(
    route: ControlRoute, scheduled_at: datetime, title: str | None, text: str
) -> str:
    return _digest(_route_token(route), as_utc(scheduled_at).isoformat(), title, text)


async def _lock_target(session: AsyncSession, destination_id: UUID) -> tuple[Platform, Destination]:
    platform = await session.scalar(
        select(Platform)
        .join(Destination)
        .where(Destination.id == destination_id)
        .with_for_update(of=Platform)
        .execution_options(populate_existing=True)
    )
    if platform is None:
        raise PlatformNotFound("Назначение не найдено")
    target = next((item for item in platform.destinations if item.id == destination_id), None)
    if target is None:
        raise PlatformNotFound("Назначение не найдено")
    return platform, target


async def _latest(session: AsyncSession, destination_id: UUID) -> ControlRoute | None:
    routes = await session.scalars(
        select(ControlRoute)
        .where(ControlRoute.destination_id == destination_id)
        .order_by(ControlRoute.version.desc())
        .limit(1)
    )
    return routes.one_or_none()


def _matches_target(route: ControlRoute, platform: Platform, target: Destination) -> bool:
    return (
        platform.enabled
        and target.enabled
        and route.platform_version == platform.version
        and route.destination_url == target.url
        and route.language == target.language
    )


async def _is_current(
    session: AsyncSession,
    route: ControlRoute,
    platform: Platform,
    target: Destination,
) -> bool:
    latest = await _latest(session, target.id)
    return latest is not None and latest.id == route.id and _matches_target(route, platform, target)


async def _route(session: AsyncSession, route_id: UUID) -> ControlRoute:
    route = await session.get(ControlRoute, route_id)
    if route is None:
        raise PlatformNotFound("Маршрут контрольного выпуска не найден")
    return route


async def _approval(session: AsyncSession, approval_id: UUID) -> ControlApproval:
    approval = await session.get(ControlApproval, approval_id, populate_existing=True)
    if approval is None:
        raise PlatformNotFound("Контрольное согласование не найдено")
    return approval


async def _attempt(session: AsyncSession, approval_id: UUID) -> ControlAttempt | None:
    attempts = await session.scalars(
        select(ControlAttempt)
        .where(ControlAttempt.approval_id == approval_id)
        .execution_options(populate_existing=True)
    )
    return attempts.one_or_none()


async def _editor_can_approve(session: AsyncSession, actor_id: UUID) -> bool:
    actor = await session.scalar(
        select(Actor)
        .where(Actor.id == actor_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if actor is None or not actor.enabled:
        return False
    try:
        authorize(await principal_for_actor(session, actor), Action.APPROVE_PUBLICATION)
    except AuthorizationError:
        return False
    return True


def _route_view(route: ControlRoute, current: bool) -> ControlRouteView:
    return ControlRouteView(
        id=route.id,
        destination_id=route.destination_id,
        version=route.version,
        platform_version=route.platform_version,
        destination_url=route.destination_url,
        language=route.language,
        adapter_key=route.adapter_key,
        route_token=_route_token(route),
        qualified_at=as_utc(route.qualified_at) if route.qualified_at is not None else None,
        current=current,
    )


def _approval_view(
    approval: ControlApproval, attempt: ControlAttempt | None
) -> ControlApprovalView:
    return ControlApprovalView(
        id=approval.id,
        route_id=approval.route_id,
        scheduled_at=as_utc(approval.scheduled_at),
        title=approval.title,
        text=approval.text,
        attempt_state=attempt.state if attempt is not None else None,
        rejection_message=_REJECTIONS.get(attempt.rejection)
        if attempt and attempt.rejection
        else None,
        can_start_new_test=_can_start_new_test(attempt),
        revoked_at=as_utc(approval.revoked_at) if approval.revoked_at is not None else None,
    )


def _can_start_new_test(attempt: ControlAttempt | None) -> bool:
    return attempt is not None and (
        attempt.state == "absent" or (attempt.state == "unknown" and not attempt.provider_reference)
    )


def _reservation(
    route: ControlRoute, approval: ControlApproval, attempt: ControlAttempt
) -> ControlAttemptReservation:
    _verify_content(route, approval)
    return ControlAttemptReservation(
        adapter_key=route.adapter_key,
        request=ControlDeliveryRequest(
            attempt_id=attempt.id,
            route_id=route.id,
            destination_url=route.destination_url,
            language=route.language,
            credential_ref=route.credential_ref,
            title=approval.title,
            text=approval.text,
        ),
        state=attempt.state,
        provider_reference=attempt.provider_reference,
    )


def _verify_content(route: ControlRoute, approval: ControlApproval) -> None:
    if approval.content_digest != _content_digest(
        route, approval.scheduled_at, approval.title, approval.text
    ):
        raise PublicationConflict("Контрольный материал отличается от согласованного")


async def propose_control_route(
    session: AsyncSession,
    destination_id: UUID,
    *,
    adapter_key: str,
    credential_ref: str,
    now: datetime,
    expected_destination_url: str | None = None,
    replace_approval_id: UUID | None = None,
) -> ControlRouteView:
    """Принять конфигурацию, подготовленную доверенным компонентом интеграции."""
    if (
        _ADAPTER_KEY.fullmatch(adapter_key) is None
        or _CREDENTIAL_REF.fullmatch(credential_ref) is None
    ):
        raise PublicationConflict("Проверьте локальную конфигурацию маршрута")
    platform, target = await _lock_target(session, destination_id)
    url = target.url
    if expected_destination_url is not None and url != expected_destination_url:
        raise PublicationConflict("Адрес аккаунта изменился во время подготовки маршрута")
    if not platform.enabled or not target.enabled or url is None:
        raise PublicationConflict("Назначение выключено или адрес аккаунта не указан")
    latest = await _latest(session, destination_id)
    if (
        latest is not None
        and _matches_target(latest, platform, target)
        and latest.adapter_key == adapter_key
        and latest.credential_ref == credential_ref
    ):
        approval = await session.scalar(
            select(ControlApproval).where(ControlApproval.route_id == latest.id)
        )
        attempt = await _attempt(session, approval.id) if approval is not None else None
        if replace_approval_id is not None:
            if (
                approval is None
                or approval.id != replace_approval_id
                or not _can_start_new_test(attempt)
            ):
                raise PublicationConflict("Откройте актуальную контрольную публикацию")
        elif (approval is None or approval.revoked_at is None) and (
            attempt is None or attempt.state != "absent"
        ):
            return _route_view(latest, True)
    route = ControlRoute(
        id=uuid4(),
        destination_id=destination_id,
        version=1 if latest is None else latest.version + 1,
        platform_version=platform.version,
        destination_url=url,
        language=target.language,
        adapter_key=adapter_key,
        credential_ref=credential_ref,
        proposed_at=as_utc(now),
    )
    session.add(route)
    return _route_view(route, True)


async def start_new_control_test(
    session: AsyncSession, principal: Principal, route_id: UUID, approval_id: UUID
) -> ControlRouteView:
    authorize(principal, Action.APPROVE_PUBLICATION)
    route = await read_control_route(session, principal, route_id)
    approval = await read_control_approval(session, principal, route_id, approval_id)
    if not route.current or not approval.can_start_new_test:
        raise PublicationConflict("Для этой попытки новая проверка недоступна")
    record = await _route(session, route.id)
    now = utc_now()
    new_route = await propose_control_route(
        session,
        route.destination_id,
        adapter_key=route.adapter_key,
        credential_ref=record.credential_ref,
        expected_destination_url=route.destination_url,
        replace_approval_id=approval_id,
        now=now,
    )
    record_audit(
        session,
        actor_id=principal.actor_id,
        subject_id=approval_id,
        action="publication.control_new_test_requested",
        now=now,
    )
    return new_route


async def read_control_route(
    session: AsyncSession, principal: Principal, route_id: UUID
) -> ControlRouteView:
    authorize(principal, Action.MANAGE_DESTINATIONS)
    route = await _route(session, route_id)
    platform, target = await _lock_target(session, route.destination_id)
    return _route_view(route, await _is_current(session, route, platform, target))


async def approve_control_route(
    session: AsyncSession, principal: Principal, route_id: UUID, data: ControlApprovalInput
) -> ControlApprovalView:
    authorize(principal, Action.APPROVE_PUBLICATION)
    route = await _route(session, route_id)
    platform, target = await _lock_target(session, route.destination_id)
    if not await _is_current(
        session, route, platform, target
    ) or data.expected_route_token != _route_token(route):
        raise PublicationConflict("Маршрут изменился и требует нового предпросмотра")
    existing = await session.scalar(
        select(ControlApproval).where(ControlApproval.route_id == route_id)
    )
    now = utc_now()
    scheduled = data.scheduled_at or (existing.scheduled_at if existing else now)
    if data.scheduled_at is None and existing and as_utc(scheduled) > now:
        raise PublicationConflict("Для этой версии маршрута уже назначена отложенная отправка")
    digest = _content_digest(route, scheduled, data.title, data.text)
    if existing is not None:
        if existing.revoked_at is not None or existing.content_digest != digest:
            raise PublicationConflict("Для этой версии маршрута уже существует контрольное решение")
        return _approval_view(existing, await _attempt(session, existing.id))
    unresolved_text = await session.scalar(
        select(ControlAttempt.id)
        .join(ControlApproval, ControlApproval.id == ControlAttempt.approval_id)
        .join(ControlRoute, ControlRoute.id == ControlApproval.route_id)
        .where(
            ControlRoute.destination_url == route.destination_url,
            ControlRoute.adapter_key == route.adapter_key,
            ControlAttempt.state == "unknown",
            ControlAttempt.provider_reference.is_(None),
            ControlApproval.text == data.text,
        )
        .limit(1)
    )
    if unresolved_text is not None:
        raise PublicationConflict(
            "Введите другой текст. Результат прошлой отправки этого текста неизвестен."
        )
    approval = ControlApproval(
        id=uuid4(),
        route_id=route_id,
        actor_id=principal.actor_id,
        title=data.title,
        text=data.text,
        content_digest=digest,
        scheduled_at=as_utc(scheduled),
        approved_at=now,
    )
    session.add(approval)
    record_audit(
        session,
        actor_id=principal.actor_id,
        subject_id=approval.id,
        action="publication.control_approved",
        now=approval.approved_at,
    )
    return _approval_view(approval, None)


async def read_control_approval(
    session: AsyncSession, principal: Principal, route_id: UUID, approval_id: UUID
) -> ControlApprovalView:
    authorize(principal, Action.APPROVE_PUBLICATION)
    approval = await _approval(session, approval_id)
    if approval.route_id != route_id:
        raise PlatformNotFound("Контрольное согласование не найдено")
    return _approval_view(approval, await _attempt(session, approval_id))


async def read_route_control_approval(
    session: AsyncSession, principal: Principal, route_id: UUID
) -> ControlApprovalView | None:
    authorize(principal, Action.APPROVE_PUBLICATION)
    approval = await session.scalar(
        select(ControlApproval)
        .where(ControlApproval.route_id == route_id)
        .execution_options(populate_existing=True)
    )
    if approval is None:
        return None
    return _approval_view(approval, await _attempt(session, approval.id))


async def revoke_control_approval(
    session: AsyncSession, principal: Principal, route_id: UUID, approval_id: UUID
) -> None:
    authorize(principal, Action.APPROVE_PUBLICATION)
    route = await _route(session, route_id)
    await _lock_target(session, route.destination_id)
    approval = await _approval(session, approval_id)
    if approval.route_id != route_id:
        raise PlatformNotFound("Контрольное согласование не найдено")
    if await _attempt(session, approval_id) is not None:
        raise PublicationConflict("Контрольный выпуск уже начат и требует сверки")
    if approval.revoked_at is None:
        approval.revoked_at = utc_now()
        record_audit(
            session,
            actor_id=principal.actor_id,
            subject_id=approval.id,
            action="publication.control_revoked",
            now=approval.revoked_at,
        )


async def reserve_control_attempt(
    session: AsyncSession, approval_id: UUID, *, now: datetime
) -> ControlAttemptReservation:
    await require_delivery_active(session)
    approval = await _approval(session, approval_id)
    route = await _route(session, approval.route_id)
    platform, target = await _lock_target(session, route.destination_id)
    approval = await _approval(session, approval_id)
    if await _attempt(session, approval_id) is not None:
        raise PublicationConflict("Контрольный выпуск уже начат и требует сверки")
    if approval.revoked_at is not None or not await _is_current(session, route, platform, target):
        raise PublicationConflict("Контрольное согласование этого маршрута недействительно")
    if as_utc(approval.scheduled_at) > as_utc(now):
        raise PublicationConflict("Запланированное время контрольного выпуска ещё не наступило")
    if not await _editor_can_approve(session, approval.actor_id):
        raise PublicationConflict("Доступ согласовавшего редактора отозван")
    attempt = ControlAttempt(
        id=uuid4(),
        approval_id=approval_id,
        state="reserved",
        reserved_at=as_utc(now),
    )
    reservation = _reservation(route, approval, attempt)
    session.add(attempt)
    record_audit(
        session,
        actor_id=None,
        subject_id=attempt.id,
        action="publication.control_reserved",
        now=attempt.reserved_at,
    )
    return reservation


async def get_control_attempt(
    session: AsyncSession, approval_id: UUID
) -> ControlAttemptReservation | None:
    approval = await _approval(session, approval_id)
    attempt = await _attempt(session, approval_id)
    if attempt is None:
        return None
    return _reservation(await _route(session, approval.route_id), approval, attempt)


def _qualify_route(
    session: AsyncSession, route: ControlRoute, *, now: datetime, actor_id: UUID | None
) -> None:
    route.qualified_at = as_utc(now)
    record_audit(
        session,
        actor_id=actor_id,
        subject_id=route.id,
        action="publication.control_qualified",
        now=route.qualified_at,
    )


async def confirm_control_publication(
    session: AsyncSession,
    principal: Principal,
    route_id: UUID,
    approval_id: UUID,
    *,
    adapter_keys: Set[str],
    without_lookup: Set[str],
) -> ControlApprovalView:
    authorize(principal, Action.APPROVE_PUBLICATION)
    route = await _route(session, route_id)
    platform, target = await _lock_target(session, route.destination_id)
    approval = await _approval(session, approval_id)
    if approval.route_id != route_id:
        raise PlatformNotFound("Контрольное согласование не найдено")
    if route.adapter_key not in adapter_keys or route.adapter_key not in without_lookup:
        raise PublicationConflict("Адаптер не разрешает подтверждение редактором")
    if approval.revoked_at is not None or not await _is_current(session, route, platform, target):
        raise PublicationConflict("Контрольное согласование этого маршрута недействительно")
    _verify_content(route, approval)
    if not await _editor_can_approve(session, approval.actor_id):
        raise PublicationConflict("Доступ согласовавшего редактора отозван")
    attempt = await _attempt(session, approval_id)
    if attempt is not None and attempt.state == "published":
        return _approval_view(approval, attempt)
    if attempt is None or attempt.state != "accepted" or not attempt.provider_reference:
        raise PublicationConflict("Подтвердите пост после ответа площадки о приёме")

    now = utc_now()
    attempt.state = "published"
    attempt.observed_at = now
    record_audit(
        session,
        actor_id=principal.actor_id,
        subject_id=attempt.id,
        action="publication.control_confirmed_by_editor",
        now=now,
    )
    _qualify_route(session, route, now=now, actor_id=principal.actor_id)
    return _approval_view(approval, attempt)


async def record_control_observation(
    session: AsyncSession, approval_id: UUID, observation: ControlObservation, *, now: datetime
) -> ControlAttemptReservation:
    approval = await _approval(session, approval_id)
    route = await _route(session, approval.route_id)
    platform, target = await _lock_target(session, route.destination_id)
    attempt = await _attempt(session, approval_id)
    if (
        attempt is None
        or attempt.id != observation.attempt_id
        or observation.destination_url != route.destination_url
        or (
            attempt.provider_reference is not None
            and observation.provider_reference is not None
            and attempt.provider_reference != observation.provider_reference
        )
    ):
        raise PublicationConflict("Результат относится к другой контрольной операции")
    _verify_content(route, approval)
    if attempt.state in ("published", "absent"):
        if observation.state != attempt.state:
            raise PublicationConflict("Итог контрольной отправки уже зафиксирован")
        return _reservation(route, approval, attempt)
    if attempt.state != observation.state or (
        observation.provider_reference is not None and attempt.provider_reference is None
    ):
        attempt.state = observation.state
        attempt.rejection = observation.rejection
        attempt.provider_reference = observation.provider_reference or attempt.provider_reference
        attempt.observed_at = as_utc(now)
        record_audit(
            session,
            actor_id=None,
            subject_id=attempt.id,
            action=f"publication.control_{observation.state}",
            now=attempt.observed_at,
        )
    if (
        observation.state == "published"
        and await _is_current(session, route, platform, target)
        and await _editor_can_approve(session, approval.actor_id)
    ):
        _qualify_route(session, route, now=now, actor_id=None)
    return _reservation(route, approval, attempt)
