from collections.abc import Mapping
from functools import partial
from uuid import UUID, uuid4

from pydantic import JsonValue, SecretStr, TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.account_fields import DestinationField
from aelev_media_engine.adapters.publication import (
    AnalyticsCapability,
    CredentialField,
    PreparedAccount,
    PublicationAccountSetup,
    PublicationIntegration,
    merge_stored_accounts,
    read_accounts,
)
from aelev_media_engine.adapters.viber.channel import discover_viber_channel
from aelev_media_engine.adapters.viber.control import (
    VIBER_ADAPTER_KEY,
    ViberControlAccount,
    ViberPublisher,
    preview_format,
    viber_channel_url,
    viber_control_text,
)
from aelev_media_engine.adapters.viber.transport import CAPTION_LIMIT, TEXT_LIMIT
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault

_CONFIGURATION = "AELEV_MEDIA_VIBER_CHANNELS_JSON"
_CHANNELS = TypeAdapter(list[ViberControlAccount])


def _matches_destination(url: str) -> bool:
    try:
        viber_channel_url(url)
    except ValueError:
        return False
    return True


async def _prepare_account(
    session: AsyncSession,
    vault: CredentialVault,
    actor_id: UUID,
    destination_url: str,
    fields: Mapping[str, SecretStr],
    previous_account: CredentialScope | None = None,
) -> PreparedAccount:
    channel_url = viber_channel_url(destination_url)
    token = fields.get("token")
    if token is None:
        raise ValueError("Укажите токен канала Viber")
    channel = await discover_viber_channel(token)
    name = fields.get("channel_name")
    if name is None and channel.scope != previous_account:
        raise ValueError("Токен относится к другому каналу Viber")
    if name is not None and channel.name.casefold() != name.get_secret_value().strip().casefold():
        raise ValueError("Название канала Viber отличается от указанного")
    if len(channel.sender_ids) != 1:
        raise ValueError("Для контрольной отправки нужен один суперадминистратор Viber")
    account = ViberControlAccount(uuid4(), channel_url, channel.id)
    credential_id = await vault.store(session, account.scope, token, actor_id=actor_id)
    return PreparedAccount(
        credential_id,
        {"channel_url": account.channel_url, "channel_id": account.channel_id},
        setup_fields={"channel_name": SecretStr(channel.name)},
    )


PUBLICATION_ACCOUNT_SETUP = PublicationAccountSetup(
    key=VIBER_ADAPTER_KEY,
    display_name="Viber",
    text_limits=(TEXT_LIMIT, CAPTION_LIMIT),
    preview_format=preview_format,
    destination_field=DestinationField(
        label="Ссылка-приглашение Viber",
        placeholder="https://invite.viber.com/?g2=…",
        description=(
            "В сведениях о канале выберите «Ссылка на канал» → «Копировать ссылку». "
            "Адрес webhook приложение задаёт автоматически."
        ),
    ),
    fields=(
        CredentialField(
            "token",
            "Токен канала Viber",
            placeholder="Вставьте токен API",
            description=(
                "В сведениях о канале откройте «Инструменты разработчика» (Developer Tools) "
                "и скопируйте токен. Он доступен только суперадминистратору канала."
            ),
        ),
        CredentialField(
            "channel_name",
            "Название канала Viber",
            secret=False,
            description="Введите название из заголовка канала в Viber.",
        ),
    ),
    prepare=_prepare_account,
    replace_legacy=_prepare_account,
    matches_destination=_matches_destination,
    analytics=(
        AnalyticsCapability(
            "Число подписчиков", "publication", "Если Viber возвращает счётчик канала."
        ),
        AnalyticsCapability(
            "Просмотры, пересылки и переходы",
            "unavailable",
            "Эти показатели доступны администратору в приложении Viber.",
        ),
    ),
)


def load_publication(
    sessions: async_sessionmaker[AsyncSession],
    image_storage: ImageStorage | None,
    *,
    stored_accounts: tuple[dict[str, JsonValue], ...] = (),
) -> PublicationIntegration | None:
    channels = read_accounts(_CONFIGURATION, _CHANNELS)
    if len({channel.channel_id for channel in channels}) != len(channels) or len(
        {channel.credential_id for channel in channels}
    ) != len(channels):
        raise ValueError("Каналы Viber и ссылки на их секреты должны быть различными")
    channels = merge_stored_accounts(_CONFIGURATION, _CHANNELS, channels, stored_accounts)
    if not channels:
        return None
    publisher = ViberPublisher(
        channels, CredentialVault.from_environment(), sessions, image_storage
    )
    return PublicationIntegration(
        VIBER_ADAPTER_KEY,
        control=publisher,
        automatic=publisher,
        validate_control=viber_control_text,
        control_lookup=False,
        audience={
            (str(channel.credential_id), channel.channel_url): partial(
                publisher.read_subscribers, channel
            )
            for channel in channels
        },
    )
