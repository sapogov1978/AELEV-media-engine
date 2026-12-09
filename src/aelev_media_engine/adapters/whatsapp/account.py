import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.publication import PreparedAccount
from aelev_media_engine.adapters.whatsapp import (
    INVITE_CODE_PATTERN,
    NEWSLETTER_ID_PATTERN,
    transport,
)
from aelev_media_engine.publication.registry import (
    InvalidPlatformAccount,
    PlatformAccountUnavailable,
)
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault
from aelev_media_engine.security.egress import ExternalResponse

_CHANNEL_URL = re.compile(
    rf"(?i:https://(?:www\.)?whatsapp\.com)/channel/({INVITE_CODE_PATTERN})/?", re.ASCII
)


def normalize_destination(url: str) -> str | None:
    match = _CHANNEL_URL.fullmatch(url)
    return f"https://whatsapp.com/channel/{match[1]}" if match else None


def _scope(newsletter_id: str) -> CredentialScope:
    return CredentialScope.for_hashed_account("whatsapp", newsletter_id, "publish")


@dataclass(frozen=True, slots=True)
class WhatsAppAccount:
    credential_id: UUID
    destination_url: str
    newsletter_id: str

    def __post_init__(self) -> None:
        if normalize_destination(self.destination_url) != self.destination_url or not re.fullmatch(
            NEWSLETTER_ID_PATTERN, self.newsletter_id
        ):
            raise ValueError("Проверьте привязку к каналу WhatsApp")

    @property
    def scope(self) -> CredentialScope:
        return _scope(self.newsletter_id)

    @property
    def credential_ref(self) -> str:
        return str(self.credential_id)


class _Newsletter(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    id: Annotated[str, Field(pattern=f"^{NEWSLETTER_ID_PATTERN}$")]
    type: Literal["newsletter"]
    invite_code: str | None = None
    role: str | None = None
    subscribers_count: object = None


def _newsletter(response: ExternalResponse, invite_code: str) -> _Newsletter:
    if response.status_code in {401, 403}:
        raise InvalidPlatformAccount("Проверьте токен и подключение номера в Whapi.Cloud")
    if response.status_code in {400, 404}:
        raise InvalidPlatformAccount("Whapi.Cloud не нашёл канал. Проверьте ссылку на канал")
    if response.status_code == 429:
        raise PlatformAccountUnavailable("Whapi.Cloud ограничил частоту запросов. Повторите позже")
    if response.status_code != 200:
        raise PlatformAccountUnavailable(
            "Whapi.Cloud не подтвердил доступ к каналу. Повторите позже"
        )
    try:
        channel = _Newsletter.model_validate_json(response.body)
    except ValidationError:
        raise PlatformAccountUnavailable("Whapi.Cloud не вернул данные канала") from None
    if channel.invite_code is not None and channel.invite_code != invite_code:
        raise InvalidPlatformAccount("Whapi.Cloud вернул данные другого канала")
    if channel.role not in {"admin", "owner"}:
        raise InvalidPlatformAccount(
            "Подключите в Whapi.Cloud номер администратора или владельца этого канала"
        )
    return channel


async def prepare_account(
    session: AsyncSession,
    vault: CredentialVault,
    actor_id: UUID,
    destination_url: str,
    fields: Mapping[str, SecretStr],
) -> PreparedAccount:
    if normalize_destination(destination_url) != destination_url:
        raise InvalidPlatformAccount(
            "Откройте канал WhatsApp и скопируйте ссылку вида https://whatsapp.com/channel/…"
        )
    token = fields.get("token")
    if token is None or not token.get_secret_value().strip():
        raise InvalidPlatformAccount("Вставьте токен подключённого номера из Whapi.Cloud")
    code = destination_url.rsplit("/", 1)[1]
    channel = _newsletter(await transport.newsletter_by_invite(token, code), code)
    credential_id = await vault.store(session, _scope(channel.id), token, actor_id=actor_id)
    return PreparedAccount(
        credential_id, {"destination_url": destination_url, "newsletter_id": channel.id}
    )


async def subscribers(
    sessions: async_sessionmaker[AsyncSession], vault: CredentialVault, account: WhatsAppAccount
) -> int | None:
    async with sessions() as session:
        token = await vault.resolve(session, account.credential_id, account.scope)
    code = account.destination_url.rsplit("/", 1)[1]
    channel = _newsletter(await transport.newsletter_by_invite(token, code), code)
    count = channel.subscribers_count
    if channel.id == account.newsletter_id and type(count) is int and 0 <= count < 2**63:
        return count
    return None
