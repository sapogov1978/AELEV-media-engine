import argparse
import warnings
from collections.abc import Awaitable, Callable
from getpass import GetPassWarning, getpass
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.publication.models import Destination, Platform
from aelev_media_engine.publication.registry import PlatformNotFound, PublicationConflict
from aelev_media_engine.security.access import (
    Action,
    AuthorizationError,
    Principal,
    authorize,
    principal_for_actor,
)
from aelev_media_engine.security.models import Actor

type CommandParsers = argparse._SubParsersAction[argparse.ArgumentParser]
type CommandHandler = Callable[
    [argparse.Namespace, async_sessionmaker[AsyncSession]], Awaitable[None]
]


async def command_editor(
    session: AsyncSession, login: str, action: Action, *, lock: bool = False
) -> Principal:
    query = select(Actor).where(Actor.login == login.lower(), Actor.enabled.is_(True))
    if lock:
        query = query.with_for_update(read=True)
    actor = await session.scalar(query)
    if actor is None:
        raise AuthorizationError("Укажите логин действующего редактора")
    principal = await principal_for_actor(session, actor)
    authorize(principal, action)
    return principal


def provider_token(label: str) -> SecretStr:
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        token = getpass(f"Введите {label}: ")
    if not token or any(char.isspace() for char in token):
        raise ValueError(f"Укажите действующий {label}")
    return SecretStr(token)


async def enabled_destination_id(session: AsyncSession, url: str) -> UUID:
    matches = (
        (
            await session.execute(
                select(Destination.id, Destination.enabled, Platform.enabled)
                .join(Platform)
                .where(Destination.url == url)
                .limit(2)
            )
        )
        .tuples()
        .all()
    )
    if len(matches) != 1:
        raise PlatformNotFound("В реестре нужен один языковой аккаунт с этим адресом")
    destination_id, destination_enabled, platform_enabled = matches[0]
    if not destination_enabled or not platform_enabled:
        raise PublicationConflict("Назначение выключено")
    return destination_id
