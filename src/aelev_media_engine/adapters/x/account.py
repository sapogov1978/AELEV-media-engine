import asyncio
import base64
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qsl, quote_plus, urlencode
from uuid import UUID

import httpcore
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.publication import PreparedAccount
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security import egress
from aelev_media_engine.security.credentials import (
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.security.egress import (
    CredentialReference,
    ExternalRequestError,
    ExternalResponse,
)
from aelev_media_engine.security.models import Credential

X_ORIGIN = "https://api.x.com"
_HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}", re.ASCII)
_PROFILE_URL = re.compile(
    r"https://(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/?", re.ASCII | re.IGNORECASE
)
_RESERVED = frozenset(
    (
        "about account compose download explore hashtag help home i intent jobs login logout "
        "messages notifications privacy search settings share signup tos"
    ).split()
)
_USER_ID = re.compile(r"[1-9][0-9]{0,18}", re.ASCII)
_GRANT_KEY = re.compile(r"v1:[a-f0-9]{64}", re.ASCII)


def normalize_destination(url: str) -> str | None:
    address, _, query = url.partition("?")
    if len(url) > 2048 or "#" in url or any(char.isspace() for char in url):
        return None
    if query:
        try:
            pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=4)
        except ValueError:
            return None
        if not pairs or any(key not in {"s", "t", "ref_src"} for key, _ in pairs):
            return None
    match = _PROFILE_URL.fullmatch(address)
    if match is None or match[1].lower() in _RESERVED:
        return None
    return f"https://x.com/{match[1].lower()}"


def _publish_scope(user_id: str) -> CredentialScope:
    return CredentialScope.for_hashed_account("x", user_id, "publish")


@dataclass(frozen=True, slots=True)
class XAccount:
    credential_id: UUID
    account_url: str
    user_id: str
    grant_id: UUID
    grant_key: str

    def __post_init__(self) -> None:
        if (
            normalize_destination(self.account_url) != self.account_url
            or not _USER_ID.fullmatch(self.user_id)
            or not _GRANT_KEY.fullmatch(self.grant_key)
        ):
            raise ValueError("Проверьте адрес и привязку профиля X")

    @property
    def scope(self) -> CredentialScope:
        return _publish_scope(self.user_id)


class _Grant(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    user_id: str
    username: str
    client_id: str
    setup_access_hash: str
    client_secret: SecretStr | None
    access_token: SecretStr
    refresh_token: SecretStr
    valid_until: int = 0
    verified_refresh: bool = False
    scopes: str | None = None

    def seal(self) -> SecretStr:
        values = self.model_dump(exclude={"access_token", "refresh_token", "client_secret"})
        return SecretStr(
            json.dumps(
                {
                    **values,
                    "access_token": self.access_token.get_secret_value(),
                    "refresh_token": self.refresh_token.get_secret_value(),
                    "client_secret": self.client_secret.get_secret_value()
                    if self.client_secret
                    else None,
                }
            )
        )

    @classmethod
    async def read(
        cls, vault: CredentialVault, session: AsyncSession, key: UUID, scope: CredentialScope
    ) -> "_Grant":
        raw = await vault.resolve(session, key, scope)
        try:
            return cls.model_validate_json(raw.get_secret_value())
        except ValidationError:
            raise CredentialUnavailable() from None


def _credential(value: str) -> str:
    if not value or len(value) > 4096 or not all(33 <= ord(char) <= 126 for char in value):
        raise ValueError("Проверьте данные доступа X")
    return value


async def _request_oauth(
    path: Literal["/2/users/me", "/2/oauth2/token"],
    authorization: str | None,
    form: dict[str, str] | None = None,
) -> ExternalResponse:
    endpoint = egress._parse_endpoint(X_ORIGIN + path)
    types = frozenset({"application/json"})
    headers = {**egress._request_headers(None, types), "host": endpoint.authority}
    if authorization is not None:
        headers["authorization"] = authorization
    content = None
    if form is not None:
        content = urlencode(form).encode("ascii")
        headers.update(
            {
                "content-type": "application/x-www-form-urlencoded",
                "content-length": str(len(content)),
            }
        )
    log_context = egress._EXTERNAL_REQUEST.set(True)
    try:
        async with asyncio.timeout(10):
            addresses = await egress._addresses(endpoint)
            async with egress._pinned_exchange(
                endpoint,
                addresses,
                ssl_context=httpcore.default_ssl_context(),
                method="POST" if form is not None else "GET",
                url=endpoint.url,
                headers=headers,
                content=content,
                timeout_seconds=10,
            ) as response:
                return await egress._read_response(response, endpoint, types, 65_536)
    except (TimeoutError, httpcore.TimeoutException):
        raise ExternalRequestError("timeout") from None
    except (httpcore.NetworkError, httpcore.ProtocolError, OSError, ValueError):
        raise ExternalRequestError("network_failed") from None
    finally:
        egress._EXTERNAL_REQUEST.reset(log_context)


async def authenticated_user(access_token: SecretStr) -> tuple[str, str]:
    token = _credential(access_token.get_secret_value())
    response = await _request_oauth("/2/users/me", f"Bearer {token}")
    if response.status_code in {401, 403}:
        raise ValueError("Проверьте токен пользователя X и право на чтение профиля")
    if response.status_code != 200:
        raise ExternalRequestError("unsupported_response")
    try:
        data = json.loads(response.body)["data"]
        user_id, username = data["id"], data["username"]
        if _USER_ID.fullmatch(user_id) and _HANDLE.fullmatch(username):
            return user_id, username.lower()
    except (ValueError, KeyError, TypeError):
        pass
    raise ExternalRequestError("unsupported_response")


async def request_token(
    client_id: str, client_secret: SecretStr | None, form: dict[str, str]
) -> ExternalResponse:
    authorization = None
    if client_secret is None:
        form["client_id"] = client_id
    else:
        pair = f"{quote_plus(client_id)}:{quote_plus(client_secret.get_secret_value())}"
        authorization = "Basic " + base64.b64encode(pair.encode("ascii")).decode("ascii")
    return await _request_oauth("/2/oauth2/token", authorization, form)


async def _refresh(grant: _Grant) -> None:
    response = await request_token(
        grant.client_id,
        grant.client_secret,
        {"grant_type": "refresh_token", "refresh_token": grant.refresh_token.get_secret_value()},
    )
    if response.status_code in {400, 401, 403}:
        raise CredentialUnavailable()
    if response.status_code != 200:
        raise ExternalRequestError("unsupported_response")
    try:
        data = json.loads(response.body)
        if (
            data["token_type"].casefold() != "bearer"
            or type(data["expires_in"]) is not int
            or data["expires_in"] <= 0
        ):
            raise ValueError
        grant.access_token = SecretStr(_credential(data["access_token"]))
        if "refresh_token" in data:
            grant.refresh_token = SecretStr(_credential(data["refresh_token"]))
        scope = data.get("scope", grant.scopes)
        if scope is not None and not isinstance(scope, str):
            raise ValueError
        grant.scopes = scope
        grant.verified_refresh = False
        grant.valid_until = int(utc_now().timestamp()) + data["expires_in"]
    except (KeyError, ValueError, TypeError, AttributeError):
        raise ExternalRequestError("unsupported_response") from None


def _grant_scope(client_id: str, refresh: str) -> CredentialScope:
    return CredentialScope.for_hashed_account("x", f"{client_id}\n{refresh}", "oauth_refresh")


async def _grant_id(session: AsyncSession, grant_scope: CredentialScope) -> UUID | None:
    records = await session.scalars(
        select(Credential.id)
        .where(
            Credential.provider == "x",
            Credential.operation == grant_scope.operation,
            Credential.account == grant_scope.account,
            Credential.revoked_at.is_(None),
        )
        .with_for_update()
    )
    return records.one_or_none()


async def record_authorized_access(
    session: AsyncSession,
    vault: CredentialVault,
    fields: Mapping[str, SecretStr],
    *,
    scopes: str,
    valid_until: int,
    actor_id: UUID,
) -> None:
    # The authenticated callback has the actual scope and expiry from X. Manual
    # setup does not, and must refresh before using its first token.
    scope = _grant_scope(
        fields["client_id"].get_secret_value(), fields["refresh_token"].get_secret_value()
    )
    identifier = await _grant_id(session, scope)
    if identifier is None:
        raise CredentialUnavailable()
    grant = await _Grant.read(vault, session, identifier, scope)
    if grant.access_token == fields["access_token"]:
        grant.scopes = scopes
        grant.valid_until = valid_until
        grant.verified_refresh = True
        await vault.rotate(session, identifier, scope, replacement=grant.seal(), actor_id=actor_id)


async def prepare_account(
    session: AsyncSession,
    vault: CredentialVault,
    actor_id: UUID,
    destination_url: str,
    fields: Mapping[str, SecretStr],
) -> PreparedAccount:
    if normalize_destination(destination_url) != destination_url:
        raise ValueError("Укажите адрес профиля X")
    access = fields["access_token"]
    access_hash = hashlib.sha256(_credential(access.get_secret_value()).encode()).hexdigest()
    client_id = _credential(fields["client_id"].get_secret_value())
    refresh = _credential(fields["refresh_token"].get_secret_value())
    client_secret = fields.get("client_secret") or None
    if client_secret:
        _credential(client_secret.get_secret_value())
    # The original grant identifies a shared refresh chain even after X rotates the token.
    grant_scope = _grant_scope(client_id, refresh)
    lock = int.from_bytes(hashlib.sha256(grant_scope.account.encode()).digest()[:8], signed=True)
    await session.execute(select(func.pg_advisory_xact_lock(lock)))
    grant_id = await _grant_id(session, grant_scope)
    if grant_id is None:
        user_id, username = await authenticated_user(access)
        if destination_url != f"https://x.com/{username}":
            raise ValueError("Токен X относится к другому профилю")
        grant = _Grant(
            user_id=user_id,
            username=username,
            client_id=client_id,
            setup_access_hash=access_hash,
            client_secret=client_secret,
            access_token=access,
            refresh_token=SecretStr(refresh),
        )
        grant_id = await vault.store(session, grant_scope, grant.seal(), actor_id=actor_id)
    else:
        grant = await _Grant.read(vault, session, grant_id, grant_scope)
        if destination_url != f"https://x.com/{grant.username}":
            raise ValueError("Доступ X относится к другому профилю")
        changed = grant.client_secret != client_secret
        if access_hash != grant.setup_access_hash:
            user_id, username = await authenticated_user(access)
            if user_id != grant.user_id or destination_url != f"https://x.com/{username}":
                raise ValueError("Токен X относится к другому профилю")
            grant.access_token = access
            grant.setup_access_hash = access_hash
            grant.valid_until = 0
            changed = True
        if changed:
            grant.client_secret = client_secret
            await vault.rotate(
                session, grant_id, grant_scope, replacement=grant.seal(), actor_id=actor_id
            )
    binding = await vault.store(
        session, _publish_scope(grant.user_id), grant.access_token, actor_id=actor_id
    )
    return PreparedAccount(
        binding,
        {
            "account_url": destination_url,
            "user_id": grant.user_id,
            "grant_id": str(grant_id),
            "grant_key": grant_scope.account,
        },
    )


async def _bound_reference(
    session: AsyncSession, vault: CredentialVault, account: XAccount, grant: _Grant, media: bool
) -> CredentialReference:
    scopes = {"tweet.read", "users.read", "tweet.write"}
    if media:
        scopes.add("media.write")
    if grant.scopes is not None and not scopes.issubset(grant.scopes.split()):
        raise CredentialUnavailable()
    current = await vault.resolve(session, account.credential_id, account.scope)
    if current != grant.access_token:
        await vault.rotate(
            session, account.credential_id, account.scope, replacement=grant.access_token
        )
    revision = await vault.revision(session, account.credential_id, account.scope)
    return CredentialReference(account.credential_id, account.scope, X_ORIGIN, revision)


async def access_reference(
    account: XAccount,
    vault: CredentialVault,
    sessions: async_sessionmaker[AsyncSession],
    *,
    media: bool = False,
) -> CredentialReference:
    scope = CredentialScope("x", account.grant_key, "oauth_refresh")
    # Commit a rotated refresh token before a subsequent provider lookup can fail.
    async with sessions.begin() as session:
        await vault.revision(session, account.credential_id, account.scope)
        await vault._read(session, account.grant_id, scope, lock=True)
        grant = await _Grant.read(vault, session, account.grant_id, scope)
        if (
            grant.user_id != account.user_id
            or account.account_url != f"https://x.com/{grant.username}"
        ):
            raise CredentialUnavailable()
        if grant.valid_until <= int(utc_now().timestamp()) + 45:
            await _refresh(grant)
            await vault.rotate(session, account.grant_id, scope, replacement=grant.seal())
        elif grant.verified_refresh:
            return await _bound_reference(session, vault, account, grant, media)
    async with sessions.begin() as session:
        await vault._read(session, account.grant_id, scope, lock=True)
        grant = await _Grant.read(vault, session, account.grant_id, scope)
        if not grant.verified_refresh:
            try:
                user_id, username = await authenticated_user(grant.access_token)
            except ValueError:
                raise CredentialUnavailable() from None
            if account.user_id != user_id or account.account_url != f"https://x.com/{username}":
                raise CredentialUnavailable()
            grant.verified_refresh = True
            await vault.rotate(session, account.grant_id, scope, replacement=grant.seal())
        return await _bound_reference(session, vault, account, grant, media)
