from collections.abc import Mapping
from uuid import UUID, uuid4

from pydantic import JsonValue, SecretStr, TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.account_fields import DeviceLink
from aelev_media_engine.adapters.publication import (
    AccountPublishers,
    AnalyticsCapability,
    CredentialField,
    PreparedAccount,
    PublicationAccountSetup,
    PublicationIntegration,
    merge_stored_accounts,
)
from aelev_media_engine.adapters.whatsapp.account import (
    WHATSAPP_ADAPTER_KEY,
    WhatsAppAccount,
    canonical_channel_url,
    channel_code,
)
from aelev_media_engine.adapters.whatsapp.device import read_device_channels, run_device_locked
from aelev_media_engine.adapters.whatsapp.formatting import (
    CAPTION_LIMIT,
    TEXT_LIMIT,
    preview_format,
    validate_control,
)
from aelev_media_engine.adapters.whatsapp.pairing import START_PATH, STATUS_PATH
from aelev_media_engine.adapters.whatsapp.pairing import (
    build_account_router as build_account_router,
)
from aelev_media_engine.adapters.whatsapp.publisher import WhatsAppPublisher
from aelev_media_engine.adapters.whatsapp.transport import RunRequest, WhatsAppClientError
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.security.credentials import CredentialVault
from aelev_media_engine.security.egress import ExternalRequestError

_ACCOUNTS = TypeAdapter(list[WhatsAppAccount])


def normalize_destination(url: str) -> str | None:
    try:
        return canonical_channel_url(url)
    except ValueError:
        return None


async def _prepare_account(
    session: AsyncSession,
    vault: CredentialVault,
    actor_id: UUID,
    destination_url: str,
    fields: Mapping[str, SecretStr],
) -> PreparedAccount:
    code = channel_code(destination_url)
    device_ref = UUID(fields["device"].get_secret_value())
    channels = await read_device_channels(session, vault, device_ref)
    channel_id = next((channel.jid for channel in channels if channel.code == code), None)
    if channel_id is None:
        try:
            result = await run_device_locked(
                session, vault, device_ref, RunRequest("inspect", code)
            )
        except WhatsAppClientError:
            raise ExternalRequestError("network_failed") from None
        if result.state != "ready" or result.channel_id is None:
            raise ValueError("Проверьте права на публикацию в канале WhatsApp")
        channel_id = result.channel_id
    account = WhatsAppAccount(uuid4(), destination_url, channel_id)
    credential_id = await vault.store(
        session, account.scope, SecretStr(str(device_ref)), actor_id=actor_id
    )
    return PreparedAccount(
        credential_id, {"channel_url": destination_url, "channel_id": channel_id}
    )


PUBLICATION_ACCOUNT_SETUP = PublicationAccountSetup(
    key=WHATSAPP_ADAPTER_KEY,
    display_name="WhatsApp Channels",
    fields=(CredentialField("device", "Связанное устройство WhatsApp"),),
    prepare=_prepare_account,
    matches_destination=lambda url: normalize_destination(url) is not None,
    device_link=DeviceLink(
        start_path=START_PATH,
        status_path=STATUS_PATH,
        instructions=(
            "Откройте WhatsApp на телефоне администратора канала. "
            "Выберите «Связанные устройства» → «Привязка устройства». "
            "Наведите камеру на QR-код."
        ),
    ),
    text_limits=(TEXT_LIMIT, CAPTION_LIMIT),
    preview_format=preview_format,
    analytics=(AnalyticsCapability("Число подписчиков", "publication"),),
)


def load_publication(
    sessions: async_sessionmaker[AsyncSession],
    image_storage: ImageStorage | None,
    *,
    stored_accounts: tuple[dict[str, JsonValue], ...] = (),
) -> PublicationIntegration:
    accounts = merge_stored_accounts("WhatsApp", _ACCOUNTS, [], stored_accounts)
    if not accounts:
        return PublicationIntegration(WHATSAPP_ADAPTER_KEY, validate_control=validate_control)
    vault = CredentialVault.from_environment()
    publishers = {
        account: WhatsAppPublisher(account, vault, sessions, image_storage) for account in accounts
    }
    delivery = AccountPublishers(
        "WhatsApp",
        {str(account.credential_id): publisher for account, publisher in publishers.items()},
    )
    return PublicationIntegration(
        WHATSAPP_ADAPTER_KEY,
        control=delivery,
        automatic=delivery,
        validate_control=validate_control,
        audience={
            (str(account.credential_id), account.channel_url): publisher.subscribers
            for account, publisher in publishers.items()
        },
    )
