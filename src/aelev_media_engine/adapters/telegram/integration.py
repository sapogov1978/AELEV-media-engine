from collections.abc import Mapping
from uuid import UUID, uuid4

from pydantic import JsonValue, SecretStr, TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.publication import (
    AccountPublishers,
    AnalyticsCapability,
    CredentialField,
    PreparedAccount,
    PublicationAccountSetup,
    PublicationIntegration,
    merge_stored_accounts,
    read_accounts,
)
from aelev_media_engine.adapters.telegram.address import canonical_telegram_channel_url
from aelev_media_engine.adapters.telegram.formatting import (
    CAPTION_LIMIT,
    TEXT_LIMIT,
    preview_format,
)
from aelev_media_engine.adapters.telegram.metrics import TelegramPublicMetrics
from aelev_media_engine.adapters.telegram.publisher import (
    TELEGRAM_ADAPTER_KEY,
    TelegramAccount,
    TelegramPublisher,
    discover_telegram_channel,
)
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.security.credentials import CredentialVault

_CONFIGURATION = "AELEV_MEDIA_TELEGRAM_CHANNELS_JSON"
_CHANNELS = TypeAdapter(list[TelegramAccount])


def normalize_destination(url: str) -> str | None:
    return canonical_telegram_channel_url(url)


async def _prepare_account(
    session: AsyncSession,
    vault: CredentialVault,
    actor_id: UUID,
    destination_url: str,
    fields: Mapping[str, SecretStr],
) -> PreparedAccount:
    if canonical_telegram_channel_url(destination_url) != destination_url:
        raise ValueError("Укажите канонический адрес публичного Telegram-канала")
    token = fields["token"]
    chat_id = await discover_telegram_channel(destination_url, token)
    account = TelegramAccount(uuid4(), destination_url, chat_id)
    credential_id = await vault.store(session, account.scope, token, actor_id=actor_id)
    return PreparedAccount(credential_id, {"channel_url": account.channel_url, "chat_id": chat_id})


PUBLICATION_ACCOUNT_SETUP = PublicationAccountSetup(
    key=TELEGRAM_ADAPTER_KEY,
    display_name="Telegram",
    text_limits=(TEXT_LIMIT, CAPTION_LIMIT),
    preview_format=preview_format,
    fields=(CredentialField("token", "Токен бота Telegram", placeholder="Вставьте API токен"),),
    prepare=_prepare_account,
    matches_destination=lambda url: canonical_telegram_channel_url(url) is not None,
    analytics=(
        AnalyticsCapability("Просмотры публичных постов", "public"),
        AnalyticsCapability("Число подписчиков", "publication"),
        AnalyticsCapability(
            "Подробная статистика канала",
            "unavailable",
            "Telegram предоставляет эти данные администраторам через клиентский API.",
        ),
    ),
)


def load_publication(
    sessions: async_sessionmaker[AsyncSession],
    image_storage: ImageStorage | None,
    *,
    stored_accounts: tuple[dict[str, JsonValue], ...] = (),
) -> PublicationIntegration:
    channels = read_accounts(_CONFIGURATION, _CHANNELS)
    if (
        len({channel.username for channel in channels}) != len(channels)
        or len({channel.chat_id for channel in channels}) != len(channels)
        or len({channel.credential_id for channel in channels}) != len(channels)
    ):
        raise ValueError("Каналы Telegram и ссылки на их секреты должны быть различными")
    channels = merge_stored_accounts(_CONFIGURATION, _CHANNELS, channels, stored_accounts)
    metrics = TelegramPublicMetrics()
    if not channels:
        return PublicationIntegration(TELEGRAM_ADAPTER_KEY, metrics=metrics)
    vault = CredentialVault.from_environment()
    publishers = {
        str(channel.credential_id): TelegramPublisher(channel, vault, sessions, image_storage)
        for channel in channels
    }
    adapters = AccountPublishers("Telegram", publishers)
    return PublicationIntegration(
        TELEGRAM_ADAPTER_KEY,
        control=adapters,
        automatic=adapters,
        metrics=metrics,
        audience={
            (str(channel.credential_id), channel.channel_url): publishers[
                str(channel.credential_id)
            ].read_subscribers
            for channel in channels
        },
    )
