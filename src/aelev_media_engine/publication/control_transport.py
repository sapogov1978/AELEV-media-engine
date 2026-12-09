from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Literal, Protocol, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, model_validator

from aelev_media_engine.editorial.models import Language
from aelev_media_engine.publication.schemas import AccountURL

type ControlState = Literal["published", "accepted", "absent", "unknown"]
type ControlRejection = Literal[
    "invalid_post", "authentication", "payment_required", "permission", "credential_unavailable"
]


@dataclass(frozen=True, slots=True)
class ControlDeliveryRequest:
    attempt_id: UUID
    route_id: UUID
    destination_url: str
    language: Language
    credential_ref: str = field(repr=False)
    title: str | None = field(repr=False)
    text: str = field(repr=False)


class ControlObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    attempt_id: UUID
    destination_url: AccountURL
    state: ControlState
    rejection: ControlRejection | None = None
    provider_reference: Annotated[str, StringConstraints(min_length=1, max_length=512)] | None = (
        None
    )
    provider_post_id: Annotated[str, StringConstraints(min_length=1, max_length=128)] | None = None
    published_at: AwareDatetime | None = None
    retry_at: AwareDatetime | None = None

    def next_check_at(self, earliest: datetime) -> datetime:
        return max(earliest, self.retry_at) if self.retry_at is not None else earliest

    @model_validator(mode="after")
    def published_has_reference(self) -> Self:
        if self.rejection is not None and (self.state != "absent" or self.provider_reference):
            raise ValueError("Отказ относится к попытке без опубликованного поста")
        if self.state == "published" and self.provider_reference is None:
            raise ValueError("Для опубликованного контрольного поста нужен внешний идентификатор")
        if self.provider_post_id is not None and self.state != "published":
            raise ValueError("ID поста подтверждается после сверки публикации")
        if self.published_at is not None and self.state != "published":
            raise ValueError("Время публикации подтверждается после сверки поста")
        return self


class ControlDeliveryAdapter(Protocol):
    def permits_target(self, request: ControlDeliveryRequest) -> bool:
        """Проверить привязку аккаунта и ссылки на секрет в локальной конфигурации."""

    async def publish(self, request: ControlDeliveryRequest) -> ControlObservation:
        """Отправить одобренный текст, используя attempt_id как ключ операции."""

    async def lookup(
        self, request: ControlDeliveryRequest, provider_reference: str | None
    ) -> ControlObservation:
        """Сверить тот же аккаунт и операцию. Возвратить absent при подтверждённом отсутствии."""
