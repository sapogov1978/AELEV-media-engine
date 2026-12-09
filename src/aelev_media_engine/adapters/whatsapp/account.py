import re
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.publication import PreparedAccount
from aelev_media_engine.adapters.whatsapp import INVITE_CODE_PATTERN, transport
from aelev_media_engine.publication.registry import (
    InvalidPlatformAccount,
    PlatformAccountUnavailable,
)
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault
from aelev_media_engine.security.egress import ExternalRequestError

_CHANNEL_URL = re.compile(
    rf"(?i:https://(?:www\.)?whatsapp\.com)/channel/({INVITE_CODE_PATTERN})/?", re.ASCII
)


def normalize_destination(url: str) -> str | None:
    match = _CHANNEL_URL.fullmatch(url)
    return f"https://whatsapp.com/channel/{match[1]}" if match else None


def _scope(channel_id: str) -> CredentialScope:
    return CredentialScope.for_hashed_account("whatsapp", channel_id, "publish")


@dataclass(frozen=True, slots=True)
class WhatsAppAccount:
    credential_id: UUID
    destination_url: str
    channel_id: str

    def __post_init__(self) -> None:
        if (
            normalize_destination(self.destination_url) != self.destination_url
            or self.destination_url.rsplit("/", 1)[1] != self.channel_id
        ):
            raise ValueError("Проверьте привязку к каналу WhatsApp")

    @property
    def scope(self) -> CredentialScope:
        return _scope(self.channel_id)

    @property
    def credential_ref(self) -> str:
        return str(self.credential_id)


class BrowserChannel(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)
    id: str = Field(pattern=f"^{INVITE_CODE_PATTERN}$")
    url: str
    name: str = Field(min_length=1, max_length=256)
    can_publish: bool
    subscribers: int | None = Field(default=None, ge=0, lt=2**63)


class _ChannelList(BaseModel):
    channels: list[BrowserChannel]


async def available_channels(profile: SecretStr, url: str | None = None) -> list[BrowserChannel]:
    try:
        response = await transport.channels(profile, url)
        if response.status_code in {401, 403}:
            raise InvalidPlatformAccount("Проверьте подключение WhatsApp Web и права на канал.")
        if response.status_code != 200:
            raise PlatformAccountUnavailable("Не удалось получить список каналов WhatsApp.")
        candidates = _ChannelList.model_validate_json(response.body).channels
    except (ExternalRequestError, ValidationError):
        raise PlatformAccountUnavailable("Служба WhatsApp Web недоступна.") from None
    return [
        c
        for c in candidates
        if c.can_publish
        and normalize_destination(c.url) == c.url
        and c.url.rsplit("/", 1)[1] == c.id
        and (url is None or c.url == url)
    ]


async def prepare_account(
    session: AsyncSession,
    vault: CredentialVault,
    actor_id: UUID,
    destination_url: str,
    fields: Mapping[str, SecretStr],
) -> PreparedAccount:
    if normalize_destination(destination_url) != destination_url:
        raise InvalidPlatformAccount("Укажите ссылку на канал WhatsApp.")
    profile = fields.get("session_id")
    if profile is None:
        raise InvalidPlatformAccount("Подключите номер WhatsApp по QR-коду.")
    matches = await available_channels(profile, destination_url)
    if len(matches) != 1:
        raise InvalidPlatformAccount("Подключённый номер не может публиковать в этом канале.")
    channel = matches[0]
    credential_id = await vault.store(session, _scope(channel.id), profile, actor_id=actor_id)
    return PreparedAccount(
        credential_id, {"destination_url": destination_url, "channel_id": channel.id}
    )


async def subscribers(
    sessions: async_sessionmaker[AsyncSession], vault: CredentialVault, account: WhatsAppAccount
) -> int | None:
    async with sessions() as session:
        profile = await vault.resolve(session, account.credential_id, account.scope)
    matches = await available_channels(profile, account.destination_url)
    return matches[0].subscribers if len(matches) == 1 else None
