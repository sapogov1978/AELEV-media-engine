from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID

from aelev_media_engine.editorial.image_api import DraftImageView
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.publication.control_transport import ControlObservation


@dataclass(frozen=True, slots=True)
class AutomaticDeliveryRequest:
    attempt_id: UUID
    route_id: UUID
    destination_id: UUID
    destination_url: str
    language: Language
    credential_ref: str = field(repr=False)
    title: str | None = field(repr=False)
    text: str = field(repr=False)
    image: DraftImageView | None = field(default=None, repr=False)
    source_url: str | None = None
    source_attribution: Literal["link", "forward"] | None = None
    editorial_tag: str | None = None
    tags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AutomaticDeliveryAdmission:
    adapter_key: str
    request: AutomaticDeliveryRequest


class AutomaticDeliveryAdapter(Protocol):
    """Локальные проверки доступны при предпросмотре до создания попытки.

    Они используют конфигурацию и содержимое запроса. В предпросмотре attempt_id нулевой.
    """

    def permits_target(self, request: AutomaticDeliveryRequest) -> bool:
        """Проверить локальную привязку аккаунта и ссылки на учётные данные."""

    def supports_content(self, request: AutomaticDeliveryRequest) -> bool:
        """Проверить, сможет ли адаптер передать весь согласованный материал."""

    async def publish(self, request: AutomaticDeliveryRequest) -> ControlObservation:
        """Отправить пост. При подтверждённом отказе вернуть absent с причиной и сроком повтора."""

    async def lookup(
        self, request: AutomaticDeliveryRequest, provider_reference: str | None
    ) -> ControlObservation:
        """Сверить итог этой попытки в согласованном аккаунте."""


def editor_confirms_delivery(adapter: AutomaticDeliveryAdapter | None) -> bool:
    """Пакет явно указывает, что видимость поста может проверить только редактор."""
    return getattr(adapter, "editor_confirms_delivery", False) is True


@runtime_checkable
class PublicationURLVerifier(Protocol):
    async def verify_publication_url(
        self, request: AutomaticDeliveryRequest, publication_url: str, *, reserved_at: datetime
    ) -> ControlObservation:
        """Проверить найденный пост через API согласованного аккаунта."""
