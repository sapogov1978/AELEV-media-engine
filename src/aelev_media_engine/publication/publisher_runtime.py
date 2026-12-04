import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.publication.automatic_admission import admit_automatic_delivery
from aelev_media_engine.publication.automatic_transport import (
    AutomaticDeliveryAdapter,
    AutomaticDeliveryRequest,
)
from aelev_media_engine.publication.automatic_worker import (
    AUTOMATIC_DELIVERY_KIND,
    build_automatic_delivery_handler,
)
from aelev_media_engine.publication.control_transport import (
    ControlDeliveryAdapter,
    ControlDeliveryRequest,
    ControlObservation,
)
from aelev_media_engine.publication.control_worker import (
    CONTROL_DELIVERY_KIND,
    build_control_delivery_handler,
)
from aelev_media_engine.publication.mastodon import (
    MASTODON_ADAPTER_KEY,
    MastodonAccount,
    MastodonPublisher,
)
from aelev_media_engine.publication.route_preparation import ConfiguredRoute
from aelev_media_engine.publication.telegram_publisher import (
    TELEGRAM_ADAPTER_KEY,
    TelegramAccount,
    TelegramPublisher,
)
from aelev_media_engine.security.credentials import CredentialVault
from aelev_media_engine.worker import JobHandler

_MASTODON_CONFIGURATION = "AELEV_MEDIA_MASTODON_ACCOUNTS_JSON"
_TELEGRAM_CONFIGURATION = "AELEV_MEDIA_TELEGRAM_CHANNELS_JSON"
_MASTODON_ACCOUNTS = TypeAdapter(list[MastodonAccount])
_TELEGRAM_CHANNELS = TypeAdapter(list[TelegramAccount])
type _DeliveryRequest = ControlDeliveryRequest | AutomaticDeliveryRequest


class _Publisher(Protocol):
    def permits_target(self, request: _DeliveryRequest) -> bool: ...

    def supports_content(self, request: _DeliveryRequest) -> bool: ...

    async def publish(self, request: _DeliveryRequest) -> ControlObservation: ...

    async def lookup(
        self, request: _DeliveryRequest, provider_reference: str | None
    ) -> ControlObservation: ...

    async def verify_publication_url(
        self, request: AutomaticDeliveryRequest, publication_url: str, *, reserved_at: datetime
    ) -> ControlObservation: ...


class _AccountPublishers:
    def __init__(
        self,
        provider: str,
        publishers: Mapping[str, _Publisher],
        routes: Mapping[str, ConfiguredRoute],
    ) -> None:
        self._provider = provider
        self._publishers = publishers
        self.routes = routes

    def permits_target(self, request: _DeliveryRequest) -> bool:
        publisher = self._publishers.get(request.credential_ref)
        return publisher is not None and publisher.permits_target(request)

    def supports_content(self, request: _DeliveryRequest) -> bool:
        publisher = self._publishers.get(request.credential_ref)
        return publisher is not None and publisher.supports_content(request)

    async def publish(self, request: _DeliveryRequest) -> ControlObservation:
        publisher = self._publisher(request)
        return await publisher.publish(request)

    async def lookup(
        self, request: _DeliveryRequest, provider_reference: str | None
    ) -> ControlObservation:
        publisher = self._publisher(request)
        return await publisher.lookup(request, provider_reference)

    async def verify_publication_url(
        self,
        request: AutomaticDeliveryRequest,
        publication_url: str,
        *,
        reserved_at: datetime,
    ) -> ControlObservation:
        publisher = self._publishers.get(request.credential_ref)
        if publisher is None:
            return ControlObservation(
                attempt_id=request.attempt_id,
                destination_url=request.destination_url,
                state="unknown",
            )
        return await publisher.verify_publication_url(
            request, publication_url, reserved_at=reserved_at
        )

    def _publisher(self, request: _DeliveryRequest) -> _Publisher:
        publisher = self._publishers.get(request.credential_ref)
        if publisher is None or not publisher.permits_target(request):
            raise ValueError(f"Аккаунт {self._provider} отсутствует в настройках сервиса")
        return publisher


def _read_accounts[T](setting: str, schema: TypeAdapter[list[T]]) -> list[T]:
    raw = os.environ.get(setting)
    if not raw:
        return []
    try:
        return schema.validate_json(raw)
    except ValidationError:
        raise ValueError(f"Некорректная настройка {setting}") from None


def _configured_publishers(
    sessions: async_sessionmaker[AsyncSession], image_storage: ImageStorage | None
) -> dict[str, _AccountPublishers]:
    mastodon = _read_accounts(_MASTODON_CONFIGURATION, _MASTODON_ACCOUNTS)
    telegram = _read_accounts(_TELEGRAM_CONFIGURATION, _TELEGRAM_CHANNELS)
    if not mastodon and not telegram:
        return {}
    if len({account.account_url for account in mastodon}) != len(mastodon) or len(
        {account.credential_id for account in mastodon}
    ) != len(mastodon):
        raise ValueError("Аккаунты Mastodon и ссылки на их секреты должны быть различными")
    if (
        len({account.username for account in telegram}) != len(telegram)
        or len({account.chat_id for account in telegram}) != len(telegram)
        or len({account.credential_id for account in telegram}) != len(telegram)
    ):
        raise ValueError("Каналы Telegram и ссылки на их секреты должны быть различными")
    vault = CredentialVault.from_environment()
    adapters = {}
    if mastodon:
        adapters[MASTODON_ADAPTER_KEY] = _AccountPublishers(
            "Mastodon",
            {
                str(account.credential_id): MastodonPublisher(account, vault, sessions)
                for account in mastodon
            },
            {
                account.account_url: ConfiguredRoute(
                    MASTODON_ADAPTER_KEY, account.credential_id, account.scope, vault
                )
                for account in mastodon
            },
        )
    if telegram:
        adapters[TELEGRAM_ADAPTER_KEY] = _AccountPublishers(
            "Telegram",
            {
                str(account.credential_id): TelegramPublisher(
                    account, vault, sessions, image_storage
                )
                for account in telegram
            },
            {
                account.channel_url: ConfiguredRoute(
                    TELEGRAM_ADAPTER_KEY, account.credential_id, account.scope, vault
                )
                for account in telegram
            },
        )
    return adapters


@dataclass(frozen=True, slots=True)
class PublicationRuntime:
    handlers: dict[str, JobHandler]
    control_adapter_keys: frozenset[str]
    automatic_adapter_keys: frozenset[str]
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter]
    configured_routes: Mapping[str, ConfiguredRoute]


def configure_publication_runtime(
    sessions: async_sessionmaker[AsyncSession],
    handlers: Mapping[str, JobHandler],
    *,
    control_adapters: Mapping[str, ControlDeliveryAdapter] | None = None,
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
    image_storage: ImageStorage | None = None,
) -> PublicationRuntime:
    providers = (
        _configured_publishers(sessions, image_storage)
        if control_adapters is None or automatic_adapters is None
        else {}
    )
    control: dict[str, ControlDeliveryAdapter] = dict(
        providers if control_adapters is None else control_adapters
    )
    automatic: dict[str, AutomaticDeliveryAdapter] = dict(
        providers if automatic_adapters is None else automatic_adapters
    )
    configured = dict(handlers)
    if control:
        configured[CONTROL_DELIVERY_KIND] = build_control_delivery_handler(control)
    if automatic:
        configured[AUTOMATIC_DELIVERY_KIND] = build_automatic_delivery_handler(
            automatic, admit=admit_automatic_delivery
        )
    routes = {
        url: route
        for key, provider in providers.items()
        if control.get(key) is provider and automatic.get(key) is provider
        for url, route in provider.routes.items()
    }
    return PublicationRuntime(
        configured, frozenset(control), frozenset(automatic), automatic, routes
    )
