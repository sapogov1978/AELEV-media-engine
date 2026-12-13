from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Annotated, Literal, Protocol, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, model_validator

from aelev_media_engine.editorial.models import Language
from aelev_media_engine.publication.schemas import AccountURL

ACCOUNT_RETRY_DELAY = timedelta(hours=6)

type ControlState = Literal["published", "accepted", "absent", "unknown"]
type ControlRejection = Literal[
    "invalid_post",
    "authentication",
    "payment_required",
    "permission",
    "account_not_found",
    "webhook_not_set",
    "credential_unavailable",
    "temporary_failure",
    "rate_limited",
]


REJECTION_MESSAGES = {
    "invalid_post": "Площадка отклонила содержание. Проверьте текст и вложение.",
    "authentication": "Площадка отклонила данные входа. Подключите аккаунт заново.",
    "payment_required": "Недостаточно средств. Пополните баланс площадки.",
    "permission": "Площадка запретила отправку. Проверьте права на публикацию.",
    "account_not_found": "Площадка не нашла аккаунт. Проверьте, к какому каналу относится токен.",
    "webhook_not_set": (
        "Площадка отклонила пост, потому что у канала нет webhook. "
        "Проверьте публичный HTTPS-адрес приложения и подключение webhook для этого канала."
    ),
    "credential_unavailable": "Проверьте данные доступа к аккаунту.",
    "temporary_failure": "Отправка временно недоступна. Версия ожидает повтора.",
    "rate_limited": "Площадка ограничила частоту запросов. Версия ожидает повтора.",
}

CONTROL_REJECTION_MESSAGES = {
    **REJECTION_MESSAGES,
    "temporary_failure": "Отправка временно недоступна. Позже подготовьте новый контрольный пост.",
    "rate_limited": "Площадка ограничила запросы. Позже подготовьте новый контрольный пост.",
}


class DeliveryRefused(Exception):
    """Адаптер установил, что пост не был отправлен."""

    def __init__(self, reason: ControlRejection, retry_at: datetime | None = None):
        super().__init__(reason)
        self.reason = reason
        self.retry_at = retry_at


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

    def retry_after_refusal(self, now: datetime) -> datetime:
        if self.retry_at is not None:
            return self.retry_at
        if self.rejection in {"rate_limited", "temporary_failure"}:
            return now + timedelta(minutes=5)
        return now + ACCOUNT_RETRY_DELAY

    def delivery_result(
        self, *, publishing: bool, previous_reference: str | None, now: datetime
    ) -> Self:
        if not publishing and self.rejection is not None:
            # Отказ в чтении статуса ничего не говорит о наличии поста.
            return self.model_copy(
                update={
                    "state": "unknown",
                    "rejection": None,
                    "provider_reference": previous_reference,
                    "retry_at": self.retry_after_refusal(now),
                }
            )
        if publishing and self.rejection is None and self.state in {"published", "absent"}:
            return self.model_copy(
                update={
                    "state": "accepted" if self.state == "published" else "unknown",
                    "provider_post_id": None,
                    "published_at": None,
                }
            )
        if self.rejection == "rate_limited" and self.retry_at is None:
            return self.model_copy(update={"retry_at": self.retry_after_refusal(now)})
        return self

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
