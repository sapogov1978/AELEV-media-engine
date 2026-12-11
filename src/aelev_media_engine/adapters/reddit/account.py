import re
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from pydantic import JsonValue, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.publication import PreparedAccount
from aelev_media_engine.adapters.reddit.transport import (
    BridgeOperation,
    RedditError,
    installation,
    request_bridge,
    validate_token,
)
from aelev_media_engine.publication.registry import (
    InvalidPlatformAccount,
    PlatformAccountUnavailable,
)
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault
from aelev_media_engine.security.egress import CredentialReference, ExternalRequestError

_COMMUNITY_URL = re.compile(
    r"https://(?:(?:www|old|new)\.)?reddit\.com/r/([A-Za-z0-9_]{2,21})/?",
    re.ASCII | re.IGNORECASE,
)
_READY_REFUSALS = {
    "flair_required": "Укажите метку публикации в настройках Reddit",
    "invalid_flair": "Укажите доступную метку публикации Reddit",
    "invalid_post": "Проверьте правила публикации сообщества Reddit",
    "permission": "Проверьте разрешения приложения Devvit в сообществе",
    "community_mismatch": "Укажите ссылку на приложение Devvit для этого сообщества",
}


def normalize_destination(url: str) -> str | None:
    match = _COMMUNITY_URL.fullmatch(url)
    return f"https://www.reddit.com/r/{match[1].lower()}" if match else None


def _scope(origin: str, name: str) -> CredentialScope:
    return CredentialScope.for_hashed_account("reddit", f"{origin}/{name}", "publish")


@dataclass(frozen=True, slots=True)
class RedditAccount:
    credential_id: UUID
    community_url: str
    community_name: str
    community_id: str
    installation_url: str
    flair: str | None = None

    def __post_init__(self) -> None:
        origin, identifier = installation(self.installation_url)
        if (
            normalize_destination(self.community_url) != self.community_url
            or self.community_url != f"https://www.reddit.com/r/{self.community_name}"
            or origin != self.installation_url
            or identifier != self.community_id
        ):
            raise ValueError("Проверьте ссылку на сообщество Reddit и адрес приложения Devvit")

    @property
    def scope(self) -> CredentialScope:
        return _scope(self.installation_url, self.community_name)


def _validate_identity(response: Mapping[str, JsonValue], name: str, identifier: str) -> None:
    if response.get("community") != name or response.get("community_id") != identifier:
        raise ExternalRequestError("credential_scope")


async def prepare_account(
    session: AsyncSession,
    vault: CredentialVault,
    actor_id: UUID,
    destination_url: str,
    fields: Mapping[str, SecretStr],
) -> PreparedAccount:
    normalized = normalize_destination(destination_url)
    if normalized is None or normalized != destination_url:
        raise InvalidPlatformAccount("Укажите ссылку на сообщество Reddit")
    name = normalized.rsplit("/", 1)[1]
    try:
        origin, identifier = installation(fields["installation_url"].get_secret_value())
        token = fields["token"]
        validate_token(token)
    except ValueError as error:
        raise InvalidPlatformAccount(str(error)) from None
    label = fields.get("flair")
    flair = (label.get_secret_value().strip() or None) if label is not None else None
    scope = _scope(origin, name)
    key = await vault.store(session, scope, token, actor_id=actor_id)
    revision = await vault.revision(session, key, scope)
    credential = CredentialReference(key, scope, origin, revision)
    payload: dict[str, JsonValue] = {"community": name}
    if flair is not None:
        payload["flair"] = flair
    try:
        response = await request_bridge(credential, "ready", payload, vault=vault, session=session)
    except RedditError as error:
        if error.status_code in {401, 403}:
            raise InvalidPlatformAccount("Проверьте токен и разрешения приложения Devvit") from None
        if error.status_code == 404:
            raise InvalidPlatformAccount(
                "Проверьте установку приложения Devvit в сообществе"
            ) from None
        if error.status_code == 429:
            raise PlatformAccountUnavailable(
                "Reddit ограничил частоту запросов. Повторите позже."
            ) from None
        raise ExternalRequestError("unsupported_response") from None
    reason = response.get("reason")
    if (
        response.get("state") == "refused"
        and reason == "temporary_failure"
        and response.get("community") == name
        and response.get("community_id") in (None, identifier)
    ):
        raise PlatformAccountUnavailable("Не удалось проверить установку Devvit. Повторите позже.")
    try:
        _validate_identity(response, name, identifier)
    except ExternalRequestError:
        raise InvalidPlatformAccount(
            "Укажите ссылку на приложение Devvit для этого сообщества"
        ) from None
    if response.get("state") != "ready":
        if reason == "invalid_post" and flair is not None:
            reason = "invalid_flair"
        raise InvalidPlatformAccount(
            _READY_REFUSALS.get(reason, "Проверьте настройки сообщества Reddit")
            if isinstance(reason, str)
            else "Проверьте настройки сообщества Reddit"
        )
    return PreparedAccount(
        key,
        {
            "community_url": normalized,
            "community_name": name,
            "community_id": identifier,
            "installation_url": origin,
            "flair": flair,
        },
    )


async def authorized_request(
    account: RedditAccount,
    vault: CredentialVault,
    sessions: async_sessionmaker[AsyncSession],
    operation: BridgeOperation,
    payload: Mapping[str, JsonValue] | None = None,
) -> dict[str, JsonValue]:
    fields = dict(payload or {})
    required: dict[str, JsonValue] = {"community": account.community_name}
    if operation != "ready":
        required["community_id"] = account.community_id
    for key, value in {**required, "flair": account.flair}.items():
        if key in fields and fields[key] != value:
            raise ExternalRequestError("credential_scope")
    fields.update(required)
    if account.flair is not None:
        fields["flair"] = account.flair
    async with sessions() as session:
        revision = await vault.revision(session, account.credential_id, account.scope)
    credential = CredentialReference(
        account.credential_id, account.scope, account.installation_url, revision
    )
    response = await request_bridge(credential, operation, fields, vault=vault, sessions=sessions)
    _validate_identity(response, account.community_name, account.community_id)
    return response
