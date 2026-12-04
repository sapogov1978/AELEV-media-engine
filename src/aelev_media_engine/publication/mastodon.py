"""Публикация и независимая сверка текста на настроенном аккаунте Mastodon."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Literal, cast
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.publication.automatic_content import append_publication_tags
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import (
    ControlDeliveryRequest,
    ControlObservation,
)
from aelev_media_engine.security.credentials import (
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.security.egress import (
    CredentialReference,
    ExternalRequestError,
    request_external,
)

MASTODON_ADAPTER_KEY = "mastodon"
_ACCOUNT_PATH = re.compile(r"/@[A-Za-z0-9_]{1,64}")
_ENTITY_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_PERMALINK_ID = re.compile(r"[0-9]{1,128}")
_STATUS_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.([0-9]{1,6}))?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
_JSON = ("application/json",)
type MastodonRequest = ControlDeliveryRequest | AutomaticDeliveryRequest


@dataclass(frozen=True, slots=True)
class MastodonAccount:
    credential_id: UUID
    origin: str
    account_url: str
    account_id: str
    max_characters: int = 500

    def __post_init__(self) -> None:
        try:
            origin = urlsplit(self.origin)
            profile = urlsplit(self.account_url)
            if (
                origin.scheme != "https"
                or not origin.hostname
                or origin.username is not None
                or self.origin != f"https://{origin.netloc}"
                or origin.port == 0
                or any(char.isspace() or ord(char) < 33 or char in "\\%@" for char in self.origin)
                or profile.scheme != origin.scheme
                or profile.netloc != origin.netloc
                or not _ACCOUNT_PATH.fullmatch(profile.path)
                or self.account_url != f"{self.origin}{profile.path}"
                or not _ENTITY_ID.fullmatch(self.account_id)
                or not isinstance(self.credential_id, UUID)
                or type(self.max_characters) is not int
                or not 1 <= self.max_characters <= 32_000
            ):
                raise ValueError
        except ValueError:
            raise ValueError("Некорректная конфигурация аккаунта Mastodon") from None

    @property
    def scope(self) -> CredentialScope:
        identity = json.dumps((self.account_url, self.account_id), separators=(",", ":")).encode()
        return CredentialScope(
            MASTODON_ADAPTER_KEY, f"v1:{sha256(identity).hexdigest()}", "publish"
        )


def _public_text(request: MastodonRequest) -> str | None:
    if not request.text.strip():
        return None
    parts = [part for part in (request.title, request.text) if part is not None]
    tags: tuple[str, ...] = ()
    if not isinstance(request, ControlDeliveryRequest):
        tags = request.tags
        if request.image is not None or request.editorial_tag is not None:
            return None
        if request.source_attribution == "link" and request.source_url:
            parts.append(request.source_url)
        elif request.source_attribution is not None or request.source_url is not None:
            return None
    value = append_publication_tags("\n\n".join(parts), tags)
    if "\x00" in value or "\r" in value or value != value.strip():
        return None
    return value


def _language(request: MastodonRequest) -> str:
    # Mastodon принимает код ISO 639-1, скрипт остаётся в самом тексте.
    return "sr" if request.language == "sr-Latn" else request.language.value


def _observation(
    request: MastodonRequest,
    state: Literal["accepted", "published", "unknown"] = "unknown",
    reference: str | None = None,
    *,
    provider_post_id: str | None = None,
) -> ControlObservation:
    return ControlObservation(
        attempt_id=request.attempt_id,
        destination_url=request.destination_url,
        state=state,
        provider_reference=reference,
        provider_post_id=provider_post_id,
    )


def _receipt(request: MastodonRequest, status_id: str) -> str:
    return f"mastodon:v1:{request.attempt_id}:{status_id}"


def _receipt_status(request: MastodonRequest, reference: str | None) -> str | None:
    prefix = _receipt(request, "")
    if reference is None or not reference.startswith(prefix):
        return None
    status_id = reference.removeprefix(prefix)
    return status_id if _ENTITY_ID.fullmatch(status_id) else None


def _created_for_attempt(value: object, reserved_at: datetime) -> bool:
    match = _STATUS_TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return False
    try:
        created_at = datetime.fromisoformat(match[0])
    except ValueError:
        return False
    # Точность ответа Mastodon может быть ниже точности записи попытки.
    precision = 10 ** (6 - len(match[1] or ""))
    elapsed = created_at - reserved_at
    return -timedelta(microseconds=precision) < elapsed <= timedelta(seconds=60)


class MastodonPublisher:
    def __init__(
        self,
        account: MastodonAccount,
        vault: CredentialVault,
        sessions: async_sessionmaker[AsyncSession],
    ) -> None:
        self._account = account
        self._vault = vault
        self._sessions = sessions
        self._scope = account.scope

    def permits_target(self, request: MastodonRequest) -> bool:
        return (
            request.destination_url == self._account.account_url
            and request.credential_ref == str(self._account.credential_id)
        )

    def supports_content(self, request: MastodonRequest) -> bool:
        text = _public_text(request)
        return text is not None and len(text) <= self._account.max_characters

    def _is_account(self, value: object) -> bool:
        return (
            isinstance(value, dict)
            and value.get("id") == self._account.account_id
            and value.get("url") == self._account.account_url
        )

    def _status_id(self, payload: dict[str, object], request: MastodonRequest) -> str | None:
        status_id = payload.get("id")
        if (
            not isinstance(status_id, str)
            or not _ENTITY_ID.fullmatch(status_id)
            or not self._is_account(payload.get("account"))
            or payload.get("visibility") != "public"
            or payload.get("language") != _language(request)
            or payload.get("spoiler_text") != ""
            or payload.get("media_attachments") != []
            or payload.get("poll") is not None
            or payload.get("quote") is not None
            or "reblog" not in payload
            or payload["reblog"] is not None
            or "in_reply_to_id" not in payload
            or payload["in_reply_to_id"] is not None
        ):
            return None
        return status_id

    async def _json(
        self,
        credential: CredentialReference,
        path: str,
        *,
        publication: dict[str, str] | None = None,
        idempotency_key: UUID | None = None,
    ) -> dict[str, object] | None:
        try:
            response = await request_external(
                self._scope,
                self._account.origin + path,
                credential,
                vault=self._vault,
                credential_sessions=self._sessions,
                allowed_origins=(self._account.origin,),
                allowed_content_types=_JSON,
                max_body_bytes=131_072,
                timeout_seconds=5.0,
                max_redirects=0,
                publication_json=json.dumps(publication).encode()
                if publication is not None
                else None,
                idempotency_key=idempotency_key,
            )
            if not 200 <= response.status_code < 300:
                return None
            decoded = json.loads(response.body)
        except (ExternalRequestError, SQLAlchemyError, ValueError, RecursionError):
            return None
        return cast(dict[str, object], decoded) if isinstance(decoded, dict) else None

    async def _verified_credential(self) -> CredentialReference | None:
        try:
            async with self._sessions() as session:
                version = await self._vault.revision(
                    session, self._account.credential_id, self._scope
                )
        except (CredentialUnavailable, SQLAlchemyError):
            return None
        credential = CredentialReference(
            self._account.credential_id, self._scope, self._account.origin, revision=version
        )
        verified = await self._json(credential, "/api/v1/accounts/verify_credentials")
        return credential if self._is_account(verified) else None

    async def publish(self, request: MastodonRequest) -> ControlObservation:
        text = _public_text(request)
        if (
            not self.permits_target(request)
            or text is None
            or len(text) > self._account.max_characters
        ):
            return _observation(request)
        credential = await self._verified_credential()
        if credential is None:
            return _observation(request)
        status = await self._json(
            credential,
            "/api/v1/statuses",
            publication={
                "status": text,
                "language": _language(request),
                "visibility": "public",
                "spoiler_text": "",
            },
            idempotency_key=request.attempt_id,
        )
        status_id = self._status_id(status, request) if status is not None else None
        return (
            _observation(request, "accepted", _receipt(request, status_id))
            if status_id is not None
            else _observation(request)
        )

    async def lookup(
        self, request: MastodonRequest, provider_reference: str | None
    ) -> ControlObservation:
        status_id = _receipt_status(request, provider_reference)
        if status_id is None:
            return _observation(request)
        return await self._verify_status(request, status_id)

    async def verify_publication_url(
        self,
        request: AutomaticDeliveryRequest,
        publication_url: str,
        *,
        reserved_at: datetime,
    ) -> ControlObservation:
        prefix = f"{self._account.account_url}/"
        status_id = publication_url.removeprefix(prefix)
        if (
            status_id == publication_url
            or _PERMALINK_ID.fullmatch(status_id) is None
            or reserved_at.utcoffset() is None
        ):
            return _observation(request)
        return await self._verify_status(request, status_id, reserved_at=reserved_at)

    async def _verify_status(
        self, request: MastodonRequest, status_id: str, *, reserved_at: datetime | None = None
    ) -> ControlObservation:
        text = _public_text(request)
        if text is None or not self.permits_target(request):
            return _observation(request)
        path = f"/api/v1/statuses/{status_id}"
        credential = await self._verified_credential()
        if credential is None:
            return _observation(request)
        status = await self._json(credential, path)
        if status is None or self._status_id(status, request) != status_id:
            return _observation(request)
        if reserved_at is not None and (
            status.get("url") != f"{self._account.account_url}/{status_id}"
            or status.get("edited_at") is not None
            or not _created_for_attempt(status.get("created_at"), reserved_at)
        ):
            return _observation(request)
        source = await self._json(credential, f"{path}/source")
        if (
            source is None
            or source.get("id") != status_id
            or source.get("text") != text
            or source.get("spoiler_text") != ""
        ):
            return _observation(request)
        return _observation(
            request, "published", _receipt(request, status_id), provider_post_id=status_id
        )
