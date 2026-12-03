import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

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
    MastodonRequest,
)
from aelev_media_engine.security.credentials import CredentialVault
from aelev_media_engine.worker import JobHandler

_MASTODON_CONFIGURATION = "AELEV_MEDIA_MASTODON_ACCOUNTS_JSON"
_ACCOUNT_LIST = TypeAdapter(list[MastodonAccount])


class _MastodonAccounts:
    def __init__(
        self, accounts: list[MastodonAccount], sessions: async_sessionmaker[AsyncSession]
    ) -> None:
        if len({account.account_url for account in accounts}) != len(accounts) or len(
            {account.credential_id for account in accounts}
        ) != len(accounts):
            raise ValueError("Аккаунты Mastodon и ссылки на их секреты должны быть различными")
        vault = CredentialVault.from_environment()
        self._publishers = {
            str(account.credential_id): MastodonPublisher(account, vault, sessions)
            for account in accounts
        }

    def permits_target(self, request: MastodonRequest) -> bool:
        publisher = self._publishers.get(request.credential_ref)
        return publisher is not None and publisher.permits_target(request)

    def supports_content(self, request: MastodonRequest) -> bool:
        publisher = self._publishers.get(request.credential_ref)
        return publisher is not None and publisher.supports_content(request)

    async def publish(self, request: MastodonRequest) -> ControlObservation:
        publisher = self._publisher(request)
        return await publisher.publish(request)

    async def lookup(
        self, request: MastodonRequest, provider_reference: str | None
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

    def _publisher(self, request: MastodonRequest) -> MastodonPublisher:
        publisher = self._publishers.get(request.credential_ref)
        if publisher is None or not publisher.permits_target(request):
            raise ValueError("Аккаунт Mastodon отсутствует в настройках сервиса")
        return publisher


@dataclass(frozen=True, slots=True)
class PublicationRuntime:
    handlers: dict[str, JobHandler]
    control_adapter_keys: frozenset[str]
    automatic_adapter_keys: frozenset[str]
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter]


def configure_publication_runtime(
    sessions: async_sessionmaker[AsyncSession],
    handlers: Mapping[str, JobHandler],
    *,
    control_adapters: Mapping[str, ControlDeliveryAdapter] | None = None,
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
) -> PublicationRuntime:
    mastodon = None
    config = os.environ.get(_MASTODON_CONFIGURATION)
    if config and (control_adapters is None or automatic_adapters is None):
        try:
            accounts = _ACCOUNT_LIST.validate_json(config)
        except ValidationError:
            raise ValueError(f"Некорректная настройка {_MASTODON_CONFIGURATION}") from None
        if accounts:
            mastodon = _MastodonAccounts(accounts, sessions)
    control = dict(control_adapters or {})
    automatic = dict(automatic_adapters or {})
    if mastodon is not None:
        if control_adapters is None:
            control[MASTODON_ADAPTER_KEY] = mastodon
        if automatic_adapters is None:
            automatic[MASTODON_ADAPTER_KEY] = mastodon
    configured = dict(handlers)
    if control:
        configured[CONTROL_DELIVERY_KIND] = build_control_delivery_handler(control)
    if automatic:
        configured[AUTOMATIC_DELIVERY_KIND] = build_automatic_delivery_handler(
            automatic, admit=admit_automatic_delivery
        )
    return PublicationRuntime(configured, frozenset(control), frozenset(automatic), automatic)
