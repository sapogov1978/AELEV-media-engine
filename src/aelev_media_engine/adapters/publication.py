import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from pydantic import TypeAdapter, ValidationError

from aelev_media_engine.publication.automatic_transport import (
    AutomaticDeliveryAdapter,
    AutomaticDeliveryRequest,
)
from aelev_media_engine.publication.control_transport import (
    ControlDeliveryAdapter,
    ControlDeliveryRequest,
    ControlObservation,
)


@dataclass(frozen=True, slots=True)
class PublicationIntegration:
    key: str
    control: ControlDeliveryAdapter | None = None
    automatic: AutomaticDeliveryAdapter | None = None
    validate_control: Callable[[str | None, str], str] | None = None
    control_lookup: bool = True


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
