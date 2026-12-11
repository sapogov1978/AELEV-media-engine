from collections.abc import Mapping
from functools import partial
from uuid import UUID, uuid4

from pydantic import JsonValue, SecretStr, TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.facebook.account import (
    FACEBOOK_ADAPTER_KEY,
    FacebookAccount,
    canonical_facebook_page_url,
    discover_facebook_page,
)
from aelev_media_engine.adapters.facebook.formatting import (
    CAPTION_LIMIT,
    TEXT_LIMIT,
    preview_format,
    validate_control,
)
from aelev_media_engine.adapters.facebook.metrics import FacebookMetrics
from aelev_media_engine.adapters.facebook.publisher import FacebookPublisher
from aelev_media_engine.adapters.publication import (
    AccountPublishers,
    AnalyticsCapability,
    CredentialField,
    PreparedAccount,
    PublicationAccountSetup,
    PublicationIntegration,
    merge_stored_accounts,
)
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.security.credentials import CredentialVault

_ACCOUNTS = TypeAdapter(list[FacebookAccount])


def normalize_destination(url: str) -> str | None:
    return canonical_facebook_page_url(url)


async def _prepare_account(
    session: AsyncSession,
    vault: CredentialVault,
    actor_id: UUID,
    destination_url: str,
    fields: Mapping[str, SecretStr],
) -> PreparedAccount:
    if canonical_facebook_page_url(destination_url) != destination_url:
        raise ValueError("Укажите адрес страницы Facebook")
    token = fields["token"]
    page_id = await discover_facebook_page(destination_url, token)
    account = FacebookAccount(uuid4(), destination_url, page_id)
    credential_id = await vault.store(session, account.scope, token, actor_id=actor_id)
    return PreparedAccount(credential_id, {"page_url": account.page_url, "page_id": page_id})


PUBLICATION_ACCOUNT_SETUP = PublicationAccountSetup(
    key=FACEBOOK_ADAPTER_KEY,
    display_name="Facebook",
    fields=(CredentialField("token", "Токен страницы Facebook", placeholder="Вставьте API токен"),),
    prepare=_prepare_account,
    matches_destination=lambda url: canonical_facebook_page_url(url) is not None,
    text_limits=(TEXT_LIMIT, CAPTION_LIMIT),
    preview_format=preview_format,
    analytics=(
        AnalyticsCapability("Число подписчиков", "publication"),
        AnalyticsCapability(
            "Реакции, комментарии и репосты",
            "publication",
            "Адаптер показывает счётчики, которые вернул API страницы.",
        ),
    ),
)


def load_publication(
    sessions: async_sessionmaker[AsyncSession],
    image_storage: ImageStorage | None,
    *,
    stored_accounts: tuple[dict[str, JsonValue], ...] = (),
) -> PublicationIntegration:
    accounts = merge_stored_accounts("Facebook", _ACCOUNTS, [], stored_accounts)
    if not accounts:
        return PublicationIntegration(FACEBOOK_ADAPTER_KEY)
    vault = CredentialVault.from_environment()
    metrics = FacebookMetrics(
        {str(account.credential_id): account for account in accounts}, vault, sessions
    )
    publishers = AccountPublishers(
        "Facebook",
        {
            str(account.credential_id): FacebookPublisher(account, vault, sessions, image_storage)
            for account in accounts
        },
    )
    return PublicationIntegration(
        FACEBOOK_ADAPTER_KEY,
        control=publishers,
        automatic=publishers,
        validate_control=validate_control,
        metrics=metrics,
        audience={
            (str(account.credential_id), account.page_url): partial(metrics.read_followers, account)
            for account in accounts
        },
    )
