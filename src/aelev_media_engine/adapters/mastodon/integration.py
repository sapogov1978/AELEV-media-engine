from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.mastodon.publisher import (
    MASTODON_ADAPTER_KEY,
    MastodonAccount,
    MastodonPublisher,
)
from aelev_media_engine.adapters.publication import (
    AccountPublishers,
    PublicationIntegration,
    read_accounts,
)
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.security.credentials import CredentialVault

_CONFIGURATION = "AELEV_MEDIA_MASTODON_ACCOUNTS_JSON"
_ACCOUNTS = TypeAdapter(list[MastodonAccount])


def load_publication(
    sessions: async_sessionmaker[AsyncSession], image_storage: ImageStorage | None
) -> PublicationIntegration | None:
    accounts = read_accounts(_CONFIGURATION, _ACCOUNTS)
    if not accounts:
        return None
    if len({account.account_url for account in accounts}) != len(accounts) or len(
        {account.credential_id for account in accounts}
    ) != len(accounts):
        raise ValueError("Аккаунты Mastodon и ссылки на их секреты должны быть различными")
    vault = CredentialVault.from_environment()
    adapters = AccountPublishers(
        "Mastodon",
        {
            str(account.credential_id): MastodonPublisher(account, vault, sessions)
            for account in accounts
        },
    )
    return PublicationIntegration(MASTODON_ADAPTER_KEY, control=adapters, automatic=adapters)
