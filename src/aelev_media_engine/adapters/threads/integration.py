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
from aelev_media_engine.adapters.threads.account import (
    ThreadsAccount,
    prepare_account,
)
from aelev_media_engine.adapters.threads.account import (
    normalize_destination as normalize_destination,
)
from aelev_media_engine.adapters.threads.formatting import (
    TEXT_LIMIT,
    preview_format,
    validate_control_text,
)
from aelev_media_engine.adapters.threads.metrics import ThreadsMetrics, subscribers
from aelev_media_engine.adapters.threads.oauth import AUTHORIZE_URL, CALLBACK_PATH, START_PATH
from aelev_media_engine.adapters.threads.oauth import build_account_router as build_account_router
from aelev_media_engine.adapters.threads.publisher import ThreadsPublisher
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.security.credentials import CredentialVault

_ACCOUNTS = TypeAdapter(list[ThreadsAccount])
PUBLICATION_ACCOUNT_SETUP = PublicationAccountSetup(
    key="threads",
    display_name="Threads",
    fields=(
        CredentialField("client_id", "Threads App ID", required=False, secret=False),
        CredentialField("client_secret", "Threads App Secret", required=False),
        CredentialField("access_token", "Долгосрочный токен профиля Threads"),
    ),
    prepare=prepare_account,
    browser_authorization=BrowserAuthorization(
        start_path=START_PATH,
        callback_path=CALLBACK_PATH,
        authorize_url=AUTHORIZE_URL,
        developer_url="https://developers.facebook.com/apps/",
        instructions=(
            "Создайте приложение Meta с вариантом «Access the Threads API». "
            "Добавьте разрешения на публикацию и статистику. "
            "В настройках Threads добавьте адрес возврата ниже. "
            "Вставьте ID и секрет приложения Threads, затем войдите в нужный профиль."
        ),
        client_fields=("client_id", "client_secret"),
    ),
    matches_destination=lambda url: normalize_destination(url) is not None,
    analytics=(
        AnalyticsCapability(
            "Число подписчиков", "publication", "Профиль должен дать доступ к статистике."
        ),
        AnalyticsCapability("Просмотры, отметки «Нравится», ответы и репосты", "publication"),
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
    accounts = merge_stored_accounts("Threads", _ACCOUNTS, [], stored_accounts)
    if not accounts:
        return PublicationIntegration("threads", validate_control=validate_control_text)
    vault = CredentialVault.from_environment()
    publishers = {
        str(account.credential_id): ThreadsPublisher(account, vault, sessions, image_storage)
        for account in accounts
    }
    delivery = AccountPublishers("Threads", publishers)
    return PublicationIntegration(
        "threads",
        control=delivery,
        automatic=delivery,
        validate_control=validate_control_text,
        metrics=ThreadsMetrics(publishers),
        audience={
            (key, publisher.account.account_url): partial(subscribers, publisher)
            for key, publisher in publishers.items()
        },
    )
