from functools import partial

from pydantic import JsonValue, TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.account_fields import BrowserAuthorization
from aelev_media_engine.adapters.publication import (
    AccountPublishers,
    AnalyticsCapability,
    CredentialField,
    PublicationAccountSetup,
    PublicationIntegration,
    merge_stored_accounts,
)
from aelev_media_engine.adapters.x.account import XAccount, normalize_destination, prepare_account
from aelev_media_engine.adapters.x.formatting import (
    TEXT_LIMIT,
    preview_format,
    validate_control_text,
)
from aelev_media_engine.adapters.x.metrics import XMetrics
from aelev_media_engine.adapters.x.oauth import AUTHORIZE_URL, CALLBACK_PATH, START_PATH
from aelev_media_engine.adapters.x.oauth import build_account_router as build_account_router
from aelev_media_engine.adapters.x.publisher import XPublisher
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.security.credentials import CredentialVault

_ACCOUNTS = TypeAdapter(list[XAccount])
PUBLICATION_ACCOUNT_SETUP = PublicationAccountSetup(
    key="x",
    display_name="X",
    fields=(
        CredentialField("client_id", "Client ID приложения X", secret=False),
        CredentialField(
            "client_secret", "Client Secret для конфиденциального приложения X", required=False
        ),
        CredentialField("access_token", "Токен доступа пользователя X"),
        CredentialField("refresh_token", "Токен обновления доступа X"),
    ),
    prepare=prepare_account,
    browser_authorization=BrowserAuthorization(
        start_path=START_PATH,
        callback_path=CALLBACK_PATH,
        authorize_url=AUTHORIZE_URL,
        developer_url="https://console.x.com/",
        instructions=(
            "В приложении X откройте OAuth 2.0 keys → User authentication settings. "
            "Выберите Web App. В поле Callback URI / Redirect URL вставьте адрес ниже. "
            "Если требуется Website URL, укажите адрес вашей веб-панели. Сохраните настройки. "
            "Скопируйте Client ID и выданный X Client Secret в поля этой формы."
        ),
        client_fields=("client_id", "client_secret"),
    ),
    matches_destination=lambda url: normalize_destination(url) is not None,
    analytics=(
        AnalyticsCapability(
            "Число подписчиков", "publication", "Запросы чтения оплачиваются по тарифу X."
        ),
        AnalyticsCapability(
            "Показы, отметки «Нравится», ответы и репосты",
            "publication",
            "Используются открытые счётчики публикации.",
        ),
    ),
    text_limits=(TEXT_LIMIT,),
    preview_format=preview_format,
)


def load_publication(
    sessions: async_sessionmaker[AsyncSession],
    image_storage: ImageStorage | None,
    *,
    stored_accounts: tuple[dict[str, JsonValue], ...] = (),
) -> PublicationIntegration:
    accounts = merge_stored_accounts("X", _ACCOUNTS, [], stored_accounts)
    if not accounts:
        return PublicationIntegration("x", validate_control=validate_control_text)
    vault = CredentialVault.from_environment()
    publishers = AccountPublishers(
        "X",
        {
            str(account.credential_id): XPublisher(account, vault, sessions, image_storage)
            for account in accounts
        },
    )
    metrics = XMetrics(
        {str(account.credential_id): account for account in accounts}, vault, sessions
    )
    return PublicationIntegration(
        "x",
        control=publishers,
        automatic=publishers,
        validate_control=validate_control_text,
        metrics=metrics,
        audience={
            (str(account.credential_id), account.account_url): partial(metrics.subscribers, account)
            for account in accounts
        },
    )
