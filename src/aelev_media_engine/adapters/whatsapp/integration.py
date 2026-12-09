from functools import partial

from pydantic import JsonValue, TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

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
from aelev_media_engine.adapters.whatsapp.metrics import WhatsAppMetrics
from aelev_media_engine.adapters.whatsapp.publisher import WhatsAppPublisher
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.security.credentials import CredentialVault

_ACCOUNTS = TypeAdapter(list[WhatsAppAccount])

PUBLICATION_ACCOUNT_SETUP = PublicationAccountSetup(
    key="whatsapp",
    display_name="WhatsApp",
    fields=(
        CredentialField(
            "token", "Токен подключённого номера в Whapi.Cloud", placeholder="Вставьте API токен"
        ),
    ),
    prepare=prepare_account,
    matches_destination=lambda url: normalize_destination(url) is not None,
    analytics=(
        AnalyticsCapability(
            "Число подписчиков", "publication", "Whapi.Cloud возвращает число подписчиков канала."
        ),
        AnalyticsCapability(
            "Реакции на публикацию", "publication", "Сумма реакций на опубликованный пост."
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
    accounts = merge_stored_accounts("WhatsApp", _ACCOUNTS, [], stored_accounts)
    if not accounts:
        return PublicationIntegration("whatsapp", validate_control=validate_control)
    vault = CredentialVault.from_environment()
    publisher = WhatsAppPublisher(sessions, accounts, storage=image_storage, vault=vault)
    return PublicationIntegration(
        "whatsapp",
        control=publisher,
        automatic=publisher,
        validate_control=validate_control,
        metrics=WhatsAppMetrics(sessions, accounts, vault=vault),
        audience={
            (account.credential_ref, account.destination_url): partial(
                subscribers, sessions, vault, account
            )
            for account in accounts
        },
    )
