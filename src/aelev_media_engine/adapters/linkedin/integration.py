from collections.abc import Mapping
from functools import partial
from uuid import UUID, uuid4

from pydantic import JsonValue, SecretStr, TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.linkedin.account import (
    LINKEDIN_ADAPTER_KEY,
    LinkedInAccount,
    canonical_linkedin_organization_url,
    discover_linkedin_organization,
)
from aelev_media_engine.adapters.linkedin.formatting import (
    TEXT_LIMIT,
    preview_format,
    validate_control,
)
from aelev_media_engine.adapters.linkedin.metrics import LinkedInMetrics
from aelev_media_engine.adapters.linkedin.publisher import LinkedInPublisher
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

_ACCOUNTS = TypeAdapter(list[LinkedInAccount])


def normalize_destination(url: str) -> str | None:
    return canonical_linkedin_organization_url(url)


async def _prepare_account(
    session: AsyncSession,
    vault: CredentialVault,
    actor_id: UUID,
    destination_url: str,
    fields: Mapping[str, SecretStr],
) -> PreparedAccount:
    if canonical_linkedin_organization_url(destination_url) != destination_url:
        raise ValueError("Укажите адрес страницы организации LinkedIn")
    token = fields["token"]
    organization_id = await discover_linkedin_organization(destination_url, token)
    account = LinkedInAccount(uuid4(), destination_url, organization_id)
    credential_id = await vault.store(session, account.scope, token, actor_id=actor_id)
    return PreparedAccount(
        credential_id, {"organization_url": destination_url, "organization_id": organization_id}
    )


PUBLICATION_ACCOUNT_SETUP = PublicationAccountSetup(
    key=LINKEDIN_ADAPTER_KEY,
    display_name="LinkedIn",
    fields=(CredentialField("token", "Токен доступа LinkedIn", placeholder="Вставьте API токен"),),
    prepare=_prepare_account,
    matches_destination=lambda url: canonical_linkedin_organization_url(url) is not None,
    text_limits=(TEXT_LIMIT,),
    preview_format=preview_format,
    analytics=(
        AnalyticsCapability("Число подписчиков", "publication"),
        AnalyticsCapability(
            "Показы, охват, клики по посту, реакции, комментарии и репосты",
            "publication",
            "Адаптер показывает счётчики, которые вернул API организации.",
        ),
    ),
)


def load_publication(
    sessions: async_sessionmaker[AsyncSession],
    image_storage: ImageStorage | None,
    *,
    stored_accounts: tuple[dict[str, JsonValue], ...] = (),
) -> PublicationIntegration:
    accounts = merge_stored_accounts("LinkedIn", _ACCOUNTS, [], stored_accounts)
    if not accounts:
        return PublicationIntegration(LINKEDIN_ADAPTER_KEY)
    vault = CredentialVault.from_environment()
    metrics = LinkedInMetrics(
        {str(account.credential_id): account for account in accounts}, vault, sessions
    )
    publishers = AccountPublishers(
        "LinkedIn",
        {
            str(account.credential_id): LinkedInPublisher(account, vault, sessions, image_storage)
            for account in accounts
        },
    )
    return PublicationIntegration(
        LINKEDIN_ADAPTER_KEY,
        control=publishers,
        automatic=publishers,
        validate_control=validate_control,
        metrics=metrics,
        audience={
            (str(account.credential_id), account.organization_url): partial(
                metrics.read_followers, account
            )
            for account in accounts
        },
    )
