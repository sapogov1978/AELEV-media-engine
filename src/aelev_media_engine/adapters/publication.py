import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol
from uuid import UUID

from pydantic import JsonValue, SecretStr, TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.adapters.account_fields import AnalyticsCapability as AnalyticsCapability
from aelev_media_engine.adapters.account_fields import (
    BrowserAuthorization,
    DestinationField,
    DeviceLink,
    PublicationTextLimit,
    PublishedTextFormat,
)
from aelev_media_engine.adapters.account_fields import CredentialField as CredentialField
from aelev_media_engine.adapters.discovery import adapter_modules
from aelev_media_engine.analytics.contracts import MetricsProvider
from aelev_media_engine.publication.automatic_transport import (
    AutomaticDeliveryAdapter,
    AutomaticDeliveryRequest,
)
from aelev_media_engine.publication.control_transport import (
    ControlDeliveryAdapter,
    ControlDeliveryRequest,
    ControlObservation,
)
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault


@dataclass(frozen=True, slots=True)
class PreparedAccount:
    credential_id: UUID
    options: dict[str, JsonValue]
    setup_fields: dict[str, SecretStr] = field(default_factory=dict, repr=False)


@dataclass(frozen=True, slots=True)
class PublicationAccountSetup:
    key: str
    fields: tuple[CredentialField, ...]
    prepare: Callable[
        [AsyncSession, CredentialVault, UUID, str, Mapping[str, SecretStr]],
        Awaitable[PreparedAccount],
    ]
    display_name: str | None = None
    matches_destination: Callable[[str], bool] | None = None
    analytics: tuple[AnalyticsCapability, ...] = ()
    replace_legacy: (
        Callable[
            [AsyncSession, CredentialVault, UUID, str, Mapping[str, SecretStr], CredentialScope],
            Awaitable[PreparedAccount],
        ]
        | None
    ) = None
    browser_authorization: BrowserAuthorization | None = None
    device_link: DeviceLink | None = None
    text_limits: tuple[PublicationTextLimit, ...] = ()
    preview_format: Callable[[AutomaticDeliveryRequest], PublishedTextFormat] | None = None
    destination_field: DestinationField | None = None


def account_setups() -> dict[str, PublicationAccountSetup]:
    setups: dict[str, PublicationAccountSetup] = {}
    for module in adapter_modules("integration"):
        setup = getattr(module, "PUBLICATION_ACCOUNT_SETUP", None)
        if setup is None:
            continue
        if not isinstance(setup, PublicationAccountSetup) or setup.key in setups:
            raise ValueError("Проверьте описание подключения учётных данных адаптера")
        setups[setup.key] = setup
    return setups


type AudienceReader = Callable[[], Awaitable[int | None]]
type AudienceReaders = Mapping[tuple[str, str], AudienceReader]


@dataclass(frozen=True, slots=True)
class PublicationIntegration:
    key: str
    control: ControlDeliveryAdapter | None = None
    automatic: AutomaticDeliveryAdapter | None = None
    validate_control: Callable[[str | None, str], str] | None = None
    control_lookup: bool = True
    metrics: MetricsProvider | None = None
    audience: AudienceReaders = field(default_factory=dict)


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


class AccountPublishers:
    def __init__(self, provider: str, publishers: Mapping[str, _Publisher]) -> None:
        self._provider = provider
        self._publishers = publishers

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


def read_accounts[T](setting: str, schema: TypeAdapter[list[T]]) -> list[T]:
    raw = os.environ.get(setting)
    if directory := os.environ.get("AELEV_MEDIA_ADAPTER_CONFIG_DIR", "").strip():
        path = Path(directory) / f"{setting}.json"
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            pass
        except (OSError, UnicodeError):
            raise ValueError(f"Не удалось прочитать настройку {setting}") from None
    if not raw:
        return []
    try:
        return schema.validate_json(raw)
    except ValidationError:
        raise ValueError(f"Некорректная настройка {setting}") from None


class _CredentialAccount(Protocol):
    @property
    def credential_id(self) -> UUID: ...


def merge_stored_accounts[T: _CredentialAccount](
    setting: str,
    schema: TypeAdapter[list[T]],
    configured: list[T],
    stored: tuple[dict[str, JsonValue], ...],
) -> list[T]:
    try:
        validated = schema.validate_python(list(stored))
    except ValidationError:
        raise ValueError(f"Некорректная привязка в настройке {setting}") from None
    accounts = {account.credential_id: account for account in configured}
    for account in validated:
        if accounts.setdefault(account.credential_id, account) != account:
            raise ValueError(f"Учётные данные относятся к разным аккаунтам в настройке {setting}")
    return list(accounts.values())
