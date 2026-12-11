from functools import partial

from pydantic import JsonValue, TypeAdapter
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.publication import (
    AccountPublishers,
    AnalyticsCapability,
    CredentialField,
    PublicationAccountSetup,
    PublicationIntegration,
    merge_stored_accounts,
)
from aelev_media_engine.adapters.reddit.account import (
    RedditAccount,
    authorized_request,
    normalize_destination,
    prepare_account,
)
from aelev_media_engine.adapters.reddit.formatting import (
    TEXT_LIMIT,
    TITLE_LIMIT,
    preview_format,
    validate_control,
)
from aelev_media_engine.adapters.reddit.publisher import RedditPublisher
from aelev_media_engine.adapters.reddit.transport import RedditError
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault
from aelev_media_engine.security.egress import ExternalRequestError

_ACCOUNTS = TypeAdapter(list[RedditAccount])

PUBLICATION_ACCOUNT_SETUP = PublicationAccountSetup(
    key="reddit",
    display_name="Reddit",
    fields=(
        CredentialField(
            "installation_url",
            "Адрес установки Devvit",
            secret=False,
            placeholder="Скопируйте адрес из меню приложения в Reddit",
        ),
        CredentialField(
            "token",
            "Токен приложения Devvit",
            placeholder="Вставьте API токен",
        ),
        CredentialField(
            "flair",
            "Метка поста в сообществе",
            required=False,
            secret=False,
            placeholder="Введите точное название метки",
        ),
    ),
    prepare=prepare_account,
    matches_destination=lambda url: normalize_destination(url) is not None,
    analytics=(AnalyticsCapability("Число подписчиков сообщества", "publication"),),
    text_limits=(TITLE_LIMIT, TEXT_LIMIT),
    preview_format=preview_format,
)


async def _subscribers(
    account: RedditAccount,
    vault: CredentialVault,
    sessions: async_sessionmaker[AsyncSession],
) -> int | None:
    try:
        result = await authorized_request(account, vault, sessions, "ready")
    except (CredentialUnavailable, ExternalRequestError, RedditError, SQLAlchemyError):
        return None
    if result.get("state") != "ready":
        return None
    count = result.get("subscribers")
    return count if type(count) is int and 0 <= count < 2**63 else None


def load_publication(
    sessions: async_sessionmaker[AsyncSession],
    image_storage: ImageStorage | None,
    *,
    stored_accounts: tuple[dict[str, JsonValue], ...] = (),
) -> PublicationIntegration:
    accounts = merge_stored_accounts("Reddit", _ACCOUNTS, [], stored_accounts)
    if not accounts:
        return PublicationIntegration("reddit", validate_control=validate_control)
    vault = CredentialVault.from_environment()
    publishers = AccountPublishers(
        "Reddit",
        {
            str(account.credential_id): RedditPublisher(account, vault, sessions)
            for account in accounts
        },
    )
    return PublicationIntegration(
        "reddit",
        control=publishers,
        automatic=publishers,
        validate_control=validate_control,
        audience={
            (str(account.credential_id), account.community_url): partial(
                _subscribers, account, vault, sessions
            )
            for account in accounts
        },
    )
