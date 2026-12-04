from collections.abc import Collection
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, and_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.models import Destination, Platform
from aelev_media_engine.publication.schemas import PlatformInput, PlatformUpdate
from aelev_media_engine.security.access import Action, Principal, authorize, record_audit


class PublicationConflict(ValueError):
    pass


class PublicationDeferred(PublicationConflict):
    pass


class PlatformNotFound(LookupError):
    pass


async def list_platforms(session: AsyncSession, principal: Principal) -> list[Platform]:
    authorize(principal, Action.MANAGE_DESTINATIONS)
    return list(await session.scalars(select(Platform).order_by(Platform.name, Platform.id)))


async def selected_platforms(
    session: AsyncSession, platform_ids: Collection[UUID]
) -> list[Platform]:
    if not platform_ids:
        return []
    return await _locked_platforms(session, Platform.id.in_(platform_ids))


async def platforms_by_name(session: AsyncSession, names: Collection[str]) -> list[Platform]:
    if not names:
        return []
    return await _locked_platforms(session, Platform.name.in_(names))


async def available_platform_names(session: AsyncSession) -> list[str]:
    return list(
        await session.scalars(
            select(Platform.name)
            .where(
                Platform.enabled,
                Platform.destinations.any(and_(Destination.enabled, Destination.url.is_not(None))),
            )
            .order_by(Platform.name)
        )
    )


async def _locked_platforms(session: AsyncSession, matches: ColumnElement[bool]) -> list[Platform]:
    return list(
        await session.scalars(
            select(Platform)
            .where(matches)
            .order_by(Platform.id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    )


def has_active_destination(platform: Platform) -> bool:
    return platform.enabled and any(
        destination.enabled and destination.url is not None for destination in platform.destinations
    )


async def _save_platform(
    session: AsyncSession, principal: Principal, platform: Platform, action: str
) -> Platform:
    record_audit(
        session, actor_id=principal.actor_id, subject_id=platform.id, action=action, now=utc_now()
    )
    try:
        await session.flush()
    except IntegrityError:
        raise PublicationConflict("Площадка с этим названием уже существует") from None
    return platform


async def create_platform(
    session: AsyncSession, principal: Principal, data: PlatformInput
) -> Platform:
    authorize(principal, Action.MANAGE_DESTINATIONS)
    platform = Platform(
        id=uuid4(),
        name=data.name,
        enabled=data.enabled,
        version=1,
        destinations=[
            Destination(id=uuid4(), language=item.language, url=item.url, enabled=item.enabled)
            for item in sorted(data.destinations, key=lambda item: item.language.value)
        ],
    )
    session.add(platform)
    return await _save_platform(session, principal, platform, "publication.platform_created")


async def update_platform(
    session: AsyncSession, principal: Principal, platform_id: UUID, data: PlatformUpdate
) -> Platform:
    authorize(principal, Action.MANAGE_DESTINATIONS)
    platform = await session.scalar(
        select(Platform)
        .where(Platform.id == platform_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if platform is None:
        raise PlatformNotFound("Площадка не найдена")
    if platform.version != data.expected_version:
        raise PublicationConflict("Площадка изменилась. Перечитайте её настройки.")

    requested = {item.language: item for item in data.destinations}
    changed = (platform.name, platform.enabled) != (data.name, data.enabled) or any(
        (current.url, current.enabled)
        != (requested[current.language].url, requested[current.language].enabled)
        for current in platform.destinations
    )
    if changed:
        platform.name = data.name
        platform.enabled = data.enabled
        platform.version += 1
        for current in platform.destinations:
            desired = requested[current.language]
            current.url, current.enabled = desired.url, desired.enabled
        await _save_platform(session, principal, platform, "publication.platform_updated")
    return platform
