from functools import partial

from pydantic import JsonValue, TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.account_fields import QRCodeAuthorization
from aelev_media_engine.adapters.publication import (
    AnalyticsCapability,
    CredentialField,
    PublicationAccountSetup,
    PublicationIntegration,
    merge_stored_accounts,
)
from aelev_media_engine.adapters.whatsapp.account import (
    WhatsAppAccount,
    normalize_destination,
    prepare_account,
    subscribers,
)
from aelev_media_engine.adapters.whatsapp.formatting import (
    TEXT_LIMITS,
    format_publication,
    validate_control,
)
from aelev_media_engine.adapters.whatsapp.pairing import (
    build_account_router as build_account_router,
)
from aelev_media_engine.adapters.whatsapp.publisher import WhatsAppPublisher
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.security.credentials import CredentialVault

_ACCOUNTS = TypeAdapter(list[WhatsAppAccount])

PUBLICATION_ACCOUNT_SETUP = PublicationAccountSetup(
    key="whatsapp",
    display_name="WhatsApp",
    fields=(CredentialField("session_id", "Подключённый номер WhatsApp"),),
    qr_authorization=QRCodeAuthorization(
        start_path="/channels/whatsapp/pair/start",
        status_path="/channels/whatsapp/pair/status",
        finish_path="/channels/whatsapp/pair/finish",
    ),
    prepare=prepare_account,
    matches_destination=lambda url: normalize_destination(url) is not None,
    analytics=(
        AnalyticsCapability(
            "Число подписчиков",
            "publication",
            "Доступно, если WhatsApp показывает число подписчиков.",
        ),
    ),
    text_limits=TEXT_LIMITS,
    preview_format=format_publication,
)


def load_publication(
    sessions: async_sessionmaker[AsyncSession],
    image_storage: ImageStorage | None,
    *,
    stored_accounts: tuple[dict[str, JsonValue], ...] = (),
) -> PublicationIntegration:
    current = tuple(row for row in stored_accounts if "channel_id" in row)
    accounts = merge_stored_accounts("WhatsApp", _ACCOUNTS, [], current)
    if not accounts:
        return PublicationIntegration("whatsapp", validate_control=validate_control)
    vault = CredentialVault.from_environment()
    publisher = WhatsAppPublisher(sessions, accounts, storage=image_storage, vault=vault)
    return PublicationIntegration(
        "whatsapp",
        control=publisher,
        automatic=publisher,
        validate_control=validate_control,
        audience={
            (account.credential_ref, account.destination_url): partial(
                subscribers, sessions, vault, account
            )
            for account in accounts
        },
    )
