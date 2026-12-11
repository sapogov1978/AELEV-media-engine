import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.publication import PreparedAccount
from aelev_media_engine.adapters.threads import transport
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.credentials import (
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse

_PROFILE = re.compile(r"/@([A-Za-z0-9_.]{1,30})/?", re.ASCII)
_HOSTS = {"threads.com", "www.threads.com", "threads.net", "www.threads.net"}
_REFRESH_INTERVAL = timedelta(days=7)


def normalize_destination(url: str) -> str | None:
    if any(char.isspace() or ord(char) < 32 for char in url) or "\\" in url:
        return None
    try:
        address = urlsplit(url)
    except ValueError:
        return None
    if address.scheme != "https" or address.netloc.lower() not in _HOSTS or "#" in url:
        return None
    match = _PROFILE.fullmatch(address.path)
    return profile_url(match[1].lower()) if match else None


def profile_url(username: str) -> str:
    return f"https://www.threads.com/@{username}"


def _scope(user_id: str) -> CredentialScope:
    return CredentialScope.for_hashed_account("threads", user_id, "publish")


@dataclass(frozen=True, slots=True)
class ThreadsAccount:
    credential_id: UUID
    account_url: str
    user_id: str

    def __post_init__(self) -> None:
        if normalize_destination(self.account_url) != self.account_url or not transport.identifier(
            self.user_id
        ):
            raise ValueError("Проверьте привязку профиля Threads")

    @property
    def scope(self) -> CredentialScope:
        return _scope(self.user_id)


def _account_error(status: int) -> None:
    if status in (400, 401, 403, 404):
        raise ValueError("Threads отклонил доступ. Проверьте разрешения приложения и профиля.")
    if status != 200:
        raise ExternalRequestError("unsupported_response")


async def prepare_account(
    session: AsyncSession,
    vault: CredentialVault,
    actor_id: UUID,
    destination_url: str,
    fields: Mapping[str, SecretStr],
) -> PreparedAccount:
    token = fields["access_token"]
    response = await transport.request(
        transport.VERSION + "/me", token=token, params={"fields": "id,username"}
    )
    _account_error(response.status_code)
    profile = transport.json_object(response)
    user_id = transport.identifier(profile.get("id"))
    username = profile.get("username")
    if (
        not user_id
        or not isinstance(username, str)
        or profile_url(username.lower()) != destination_url
    ):
        raise ValueError("Подключите аккаунт Threads, который указан в настройках площадки")
    quota = await transport.request(
        transport.VERSION + f"/{user_id}/threads_publishing_limit",
        token=token,
        params={"fields": "quota_usage,config"},
    )
    _account_error(quota.status_code)
    credential = await vault.store(session, _scope(user_id), token, actor_id=actor_id)
    return PreparedAccount(credential, {"account_url": destination_url, "user_id": user_id})


def long_lived_token(response: ExternalResponse) -> SecretStr:
    _account_error(response.status_code)
    body = transport.json_object(response)
    token, ttl = body.get("access_token"), body.get("expires_in")
    if not isinstance(token, str) or type(ttl) is not int or ttl <= 86400:
        raise ExternalRequestError("unsupported_response")
    value = SecretStr(token)
    transport.secret_value(value)
    return value


async def access_token(
    account: ThreadsAccount,
    vault: CredentialVault,
    sessions: async_sessionmaker[AsyncSession],
) -> SecretStr:
    async with sessions.begin() as session:
        record = await vault._read(session, account.credential_id, account.scope, lock=True)
        token = await vault.resolve(session, account.credential_id, account.scope)
        if record.updated_at + _REFRESH_INTERVAL > utc_now():
            return token
        response = await transport.request(
            "/refresh_access_token",
            params={
                "grant_type": "th_refresh_token",
                "access_token": transport.secret_value(token),
            },
        )
        try:
            replacement = long_lived_token(response)
        except ValueError:
            raise CredentialUnavailable() from None
        await vault.rotate(session, account.credential_id, account.scope, replacement=replacement)
        return replacement
