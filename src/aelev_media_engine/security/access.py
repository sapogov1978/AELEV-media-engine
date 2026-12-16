from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.security.models import Actor, ActorRole, Role, SecurityAudit


class Action(StrEnum):
    CREATE_CONTENT = "create_content"
    PROCESS_INBOX = "process_inbox"
    MANAGE_LANGUAGES = "manage_languages"
    READ_CONTENT = "read_content"
    EDIT_CONTENT = "edit_content"
    PREVIEW_CONTENT = "preview_content"
    APPROVE_PUBLICATION = "approve_publication"
    MANAGE_PUBLICATIONS = "manage_publications"
    MANAGE_SOURCES = "manage_sources"
    MANAGE_DESTINATIONS = "manage_destinations"
    MANAGE_ACTORS = "manage_actors"
    MANAGE_SETTINGS = "manage_settings"
    VIEW_REPORTS = "view_reports"
    VIEW_OPERATIONAL_METRICS = "view_operational_metrics"


@dataclass(frozen=True)
class Principal:
    actor_id: UUID
    login: str
    telegram_user_id: int | None
    roles: frozenset[Role]


class AuthorizationError(PermissionError):
    pass


_OPERATOR_ACTIONS = {
    Action.READ_CONTENT,
    Action.PREVIEW_CONTENT,
    Action.PROCESS_INBOX,
    Action.MANAGE_LANGUAGES,
}
_EDITOR_ACTIONS = _OPERATOR_ACTIONS | {
    Action.CREATE_CONTENT,
    Action.EDIT_CONTENT,
    Action.APPROVE_PUBLICATION,
    Action.MANAGE_PUBLICATIONS,
    Action.MANAGE_DESTINATIONS,
    Action.VIEW_OPERATIONAL_METRICS,
    Action.MANAGE_SOURCES,
}
MAX_TELEGRAM_USER_ID = (1 << 63) - 1


def permits(principal: Principal, action: Action) -> bool:
    if action is Action.VIEW_REPORTS or Role.ADMINISTRATOR in principal.roles:
        return True
    if Role.EDITOR in principal.roles and action in _EDITOR_ACTIONS:
        return True
    return Role.OPERATOR in principal.roles and action in _OPERATOR_ACTIONS


def authorize(principal: Principal, action: Action) -> None:
    if not permits(principal, action):
        raise AuthorizationError("Недостаточно полномочий")


async def principal_for_actor(session: AsyncSession, actor: Actor) -> Principal:
    roles = await session.scalars(select(ActorRole.role).where(ActorRole.actor_id == actor.id))
    return Principal(actor.id, actor.login, actor.telegram_user_id, frozenset(roles))


async def current_editor(session: AsyncSession, actor_id: UUID) -> Principal:
    actor = await session.scalar(
        select(Actor)
        .where(Actor.id == actor_id, Actor.enabled.is_(True))
        .with_for_update(read=True)
    )
    if actor is None:
        raise AuthorizationError("Ответственный редактор недоступен")
    principal = await principal_for_actor(session, actor)
    authorize(principal, Action.PROCESS_INBOX)
    return principal


async def resolve_telegram_actor(
    session: AsyncSession, telegram_user_id: int, *, lock: bool = False
) -> Principal | None:
    if type(telegram_user_id) is not int or not 0 < telegram_user_id <= MAX_TELEGRAM_USER_ID:
        return None
    query = select(Actor).where(Actor.telegram_user_id == telegram_user_id, Actor.enabled.is_(True))
    actor = await session.scalar(query.with_for_update(read=True) if lock else query)
    return None if actor is None else await principal_for_actor(session, actor)


def record_audit(
    session: AsyncSession,
    *,
    actor_id: UUID | None,
    subject_id: UUID,
    action: str,
    now: datetime,
) -> None:
    session.add(
        SecurityAudit(
            id=uuid4(), actor_id=actor_id, subject_id=subject_id, action=action, occurred_at=now
        )
    )
