from collections.abc import Mapping
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.models import Platform
from aelev_media_engine.security.credentials import (
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.source_adapters.telegram import canonical_telegram_channel_url


@dataclass(frozen=True, slots=True)
class ConfiguredRoute:
    adapter_key: str
    credential_id: UUID
    scope: CredentialScope
    vault: CredentialVault = field(repr=False)


async def prepare_configured_routes(
    session: AsyncSession, platform: Platform, routes: Mapping[str, ConfiguredRoute]
) -> None:
    if not platform.enabled or not routes:
        return
    for destination in platform.destinations:
        if not destination.enabled or destination.url is None:
            continue
        url = canonical_telegram_channel_url(destination.url) or destination.url
        route = routes.get(url)
        if route is None:
            continue
        try:
            await route.vault.revision(session, route.credential_id, route.scope)
        except CredentialUnavailable:
            continue
        await propose_control_route(
            session,
            destination.id,
            adapter_key=route.adapter_key,
            credential_ref=str(route.credential_id),
            now=utc_now(),
            expected_destination_url=destination.url,
        )
