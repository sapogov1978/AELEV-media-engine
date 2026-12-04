from collections.abc import Mapping
from dataclasses import replace
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import JsonValue, SecretStr, TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.mastodon.publisher import (
    MASTODON_ADAPTER_KEY,
    MastodonAccount,
    MastodonPublisher,
)
from aelev_media_engine.adapters.mastodon.transport import request_mastodon_json
from aelev_media_engine.adapters.publication import (
    AccountPublishers,
    CredentialField,
    PreparedAccount,
    PublicationAccountSetup,
    PublicationIntegration,
    merge_stored_accounts,
    read_accounts,
)
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.security.credentials import CredentialVault
from aelev_media_engine.security.egress import CredentialReference

_CONFIGURATION = "AELEV_MEDIA_MASTODON_ACCOUNTS_JSON"
_ACCOUNTS = TypeAdapter(list[MastodonAccount])


async def _prepare_account(
    session: AsyncSession,
    vault: CredentialVault,
    actor_id: UUID,
    destination_url: str,
    fields: Mapping[str, SecretStr],
) -> PreparedAccount:
    parsed = urlsplit(destination_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    declared_id = fields.get("account_id")
    account = MastodonAccount(
        uuid4(),
        origin,
        destination_url,
        declared_id.get_secret_value().strip() if declared_id is not None else "setup",
    )
    if declared_id is None:
        result = await request_mastodon_json(
            account.scope, origin, f"/api/v1/accounts/lookup?acct={parsed.path[2:]}"
        )
        if result is None or result.get("url") != destination_url:
            raise ValueError("Укажите ID аккаунта Mastodon")
        account_id = result.get("id")
        if not isinstance(account_id, str):
            raise ValueError("Укажите ID аккаунта Mastodon")
        account = replace(account, account_id=account_id)

    async with session.begin_nested():
        credential_id = await vault.store(
            session, account.scope, fields["token"], actor_id=actor_id
        )
        verified = await request_mastodon_json(
            account.scope,
            origin,
            "/api/v1/accounts/verify_credentials",
            CredentialReference(credential_id, account.scope, origin),
            vault=vault,
            session=session,
        )
        if not account.matches(verified):
            raise ValueError("Mastodon не подтвердил токен для этого аккаунта")
    return PreparedAccount(
        credential_id,
        {"origin": origin, "account_url": account.account_url, "account_id": account.account_id},
    )


PUBLICATION_ACCOUNT_SETUP = PublicationAccountSetup(
    key=MASTODON_ADAPTER_KEY,
    fields=(
        CredentialField("token", "OAuth-токен Mastodon"),
        CredentialField("account_id", "ID аккаунта Mastodon", required=False, secret=False),
    ),
    prepare=_prepare_account,
)


def load_publication(
    sessions: async_sessionmaker[AsyncSession],
    image_storage: ImageStorage | None,
    *,
    stored_accounts: tuple[dict[str, JsonValue], ...] = (),
) -> PublicationIntegration | None:
    accounts = read_accounts(_CONFIGURATION, _ACCOUNTS)
    if len({account.account_url for account in accounts}) != len(accounts) or len(
        {account.credential_id for account in accounts}
    ) != len(accounts):
        raise ValueError("Аккаунты Mastodon и ссылки на их секреты должны быть различными")
    accounts = merge_stored_accounts(_CONFIGURATION, _ACCOUNTS, accounts, stored_accounts)
    if not accounts:
        return None
    vault = CredentialVault.from_environment()
    adapters = AccountPublishers(
        "Mastodon",
        {
            str(account.credential_id): MastodonPublisher(account, vault, sessions)
            for account in accounts
        },
    )
    return PublicationIntegration(MASTODON_ADAPTER_KEY, control=adapters, automatic=adapters)
