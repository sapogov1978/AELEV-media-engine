from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.security.models import Actor, ActorRole, Role, SecurityAudit


class Action(StrEnum):
    CREATE_CONTENT = "create_content"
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


@dataclass(frozen=True)
class Resource:
    owner_id: UUID


class AuthorizationError(PermissionError):
    pass


_CONTENT_ACTIONS = {Action.READ_CONTENT, Action.EDIT_CONTENT, Action.PREVIEW_CONTENT}
_PUBLICATION_ACTIONS = {
    Action.APPROVE_PUBLICATION,
    Action.MANAGE_PUBLICATIONS,
    Action.MANAGE_DESTINATIONS,
    Action.VIEW_OPERATIONAL_METRICS,
}
_EDITOR_ACTIONS = (
    _CONTENT_ACTIONS
    | _PUBLICATION_ACTIONS
    | {
        Action.CREATE_CONTENT,
        Action.MANAGE_SOURCES,
    }
)
_ADMINISTRATOR_ACTIONS = _PUBLICATION_ACTIONS | {
    Action.READ_CONTENT,
    Action.PREVIEW_CONTENT,
    Action.MANAGE_ACTORS,
    Action.MANAGE_SETTINGS,
}
MAX_TELEGRAM_USER_ID = (1 << 63) - 1


def permits(principal: Principal, action: Action, resource: Resource | None = None) -> bool:
    if action is Action.VIEW_REPORTS:
        return True
    if Role.ADMINISTRATOR in principal.roles and action in _ADMINISTRATOR_ACTIONS:
        return True
    if Role.EDITOR in principal.roles and action in _EDITOR_ACTIONS:
        return True
    return Role.AUTHOR in principal.roles and (
        action is Action.CREATE_CONTENT
        or (
            action in _CONTENT_ACTIONS
            and resource is not None
            and resource.owner_id == principal.actor_id
        )
    )


def authorize(principal: Principal, action: Action, resource: Resource | None = None) -> None:
    if not permits(principal, action, resource):
        raise AuthorizationError("Недостаточно полномочий")


async def principal_for_actor(session: AsyncSession, actor: Actor) -> Principal:
    roles = await session.scalars(select(ActorRole.role).where(ActorRole.actor_id == actor.id))
    return Principal(actor.id, actor.login, actor.telegram_user_id, frozenset(roles))


async def resolve_telegram_actor(session: AsyncSession, telegram_user_id: int) -> Principal | None:
    if type(telegram_user_id) is not int or not 0 < telegram_user_id <= MAX_TELEGRAM_USER_ID:
        return None
    actor = await session.scalar(
        select(Actor).where(Actor.telegram_user_id == telegram_user_id, Actor.enabled.is_(True))
    )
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
