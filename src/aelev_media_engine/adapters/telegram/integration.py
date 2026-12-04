from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.publication import (
    AccountPublishers,
    PublicationIntegration,
    read_accounts,
)
from aelev_media_engine.adapters.telegram.publisher import (
    TELEGRAM_ADAPTER_KEY,
    TelegramAccount,
    TelegramPublisher,
)
from aelev_media_engine.adapters.telegram.source import canonical_telegram_channel_url
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.security.credentials import CredentialVault

_CONFIGURATION = "AELEV_MEDIA_TELEGRAM_CHANNELS_JSON"
_CHANNELS = TypeAdapter(list[TelegramAccount])


def normalize_destination(url: str) -> str | None:
    return canonical_telegram_channel_url(url)


def load_publication(
    sessions: async_sessionmaker[AsyncSession], image_storage: ImageStorage | None
) -> PublicationIntegration | None:
    channels = read_accounts(_CONFIGURATION, _CHANNELS)
    if not channels:
        return None
    if (
        len({channel.username for channel in channels}) != len(channels)
        or len({channel.chat_id for channel in channels}) != len(channels)
        or len({channel.credential_id for channel in channels}) != len(channels)
    ):
        raise ValueError("Каналы Telegram и ссылки на их секреты должны быть различными")
    vault = CredentialVault.from_environment()
    adapters = AccountPublishers(
        "Telegram",
        {
            str(channel.credential_id): TelegramPublisher(channel, vault, sessions, image_storage)
            for channel in channels
        },
    )
    return PublicationIntegration(TELEGRAM_ADAPTER_KEY, control=adapters, automatic=adapters)
