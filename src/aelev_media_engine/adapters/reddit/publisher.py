import re
from datetime import UTC, datetime, timedelta
from typing import Literal, cast
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.reddit.account import RedditAccount, authorized_request
from aelev_media_engine.adapters.reddit.formatting import render_control, render_publication
from aelev_media_engine.adapters.reddit.transport import RedditError
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import (
    ControlDeliveryRequest,
    ControlObservation,
    ControlRejection,
    ControlState,
)
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault
from aelev_media_engine.security.egress import ExternalRequestError

type RedditRequest = ControlDeliveryRequest | AutomaticDeliveryRequest

_FULLNAME = re.compile(r"t3_[a-z0-9]{1,20}")
_PERMALINK = re.compile(r"/r/([A-Za-z0-9_]+)/comments/([a-z0-9]{1,20})(?:/[A-Za-z0-9_%~-]+)?/?")
_HOSTS = {"reddit.com", "www.reddit.com", "old.reddit.com"}
_URL_EVIDENCE_WINDOW = timedelta(seconds=60)
_REFUSALS = {"invalid_post", "permission", "temporary_failure", "rate_limited"}
_GATEWAY_REFUSALS: dict[int, ControlRejection] = {
    401: "authentication",
    403: "permission",
    429: "rate_limited",
}


def _text(request: RedditRequest) -> tuple[str, str]:
    if isinstance(request, AutomaticDeliveryRequest):
        return render_publication(request)
    return render_control(request.title, request.text)


def _observation(
    request: RedditRequest,
    state: ControlState = "unknown",
    *,
    reference: str | None = None,
    retry_at: datetime | None = None,
    rejection: ControlRejection | None = None,
) -> ControlObservation:
    return ControlObservation(
        attempt_id=request.attempt_id,
        destination_url=request.destination_url,
        state=state,
        provider_reference=reference,
        retry_at=retry_at,
        rejection=rejection,
    )


def _reference_prefix(attempt_id: UUID) -> str:
    return f"reddit:v1:{attempt_id}:"


def publication_receipt(attempt_id: UUID, provider_reference: str | None) -> str | None:
    prefix = _reference_prefix(attempt_id)
    if provider_reference is None or not provider_reference.startswith(prefix):
        return None
    return _fullname(provider_reference.removeprefix(prefix))


def _fullname(value: JsonValue) -> str | None:
    return value if isinstance(value, str) and _FULLNAME.fullmatch(value) else None


def _published_at(value: JsonValue) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value)
        return instant.astimezone(UTC) if instant.utcoffset() is not None else None
    except (OverflowError, ValueError):
        return None


class RedditPublisher:
    def __init__(
        self,
        account: RedditAccount,
        vault: CredentialVault,
        sessions: async_sessionmaker[AsyncSession],
    ) -> None:
        self._account = account
        self._vault = vault
        self._sessions = sessions

    def permits_target(self, request: RedditRequest) -> bool:
        return (
            request.destination_url == self._account.community_url
            and request.credential_ref == str(self._account.credential_id)
        )

    def supports_content(self, request: RedditRequest) -> bool:
        try:
            _text(request)
        except ValueError:
            return False
        return True

    def _data(self, request: RedditRequest) -> dict[str, JsonValue]:
        title, body = _text(request)
        return {"attempt_id": str(request.attempt_id), "title": title, "body": body}

    async def _exchange(
        self, operation: Literal["publish", "lookup"], data: dict[str, JsonValue]
    ) -> dict[str, JsonValue]:
        return await authorized_request(self._account, self._vault, self._sessions, operation, data)

    async def publish(self, request: RedditRequest) -> ControlObservation:
        if not self.permits_target(request):
            return _observation(request)
        try:
            data = self._data(request)
        except ValueError:
            return _observation(request, "absent", rejection="invalid_post")
        try:
            reply = await self._exchange("publish", data)
        except CredentialUnavailable:
            return _observation(request, "absent", rejection="credential_unavailable")
        except RedditError as error:
            rejection = _GATEWAY_REFUSALS.get(error.status_code)
            return _observation(
                request,
                "absent" if rejection is not None else "unknown",
                retry_at=error.retry_at,
                rejection=rejection,
            )
        except (ExternalRequestError, SQLAlchemyError):
            return _observation(request)
        identifier = reply.get("post_id")
        if (fullname := _fullname(identifier)) is not None:
            if reply.get("state") in ("accepted", "published"):
                reference = _reference_prefix(request.attempt_id) + fullname
                return _observation(request, "accepted", reference=reference)
        elif (
            identifier is None
            and reply.get("state") == "refused"
            and isinstance(reason := reply.get("reason"), str)
            and reason in _REFUSALS
        ):
            return _observation(request, "absent", rejection=cast(ControlRejection, reason))
        return _observation(request)

    async def lookup(
        self, request: RedditRequest, provider_reference: str | None
    ) -> ControlObservation:
        if not self.permits_target(request):
            return _observation(request)
        fullname = publication_receipt(request.attempt_id, provider_reference)
        if provider_reference is not None and fullname is None:
            return _observation(request)
        return await self._verify(request, fullname)

    async def verify_publication_url(
        self,
        request: AutomaticDeliveryRequest,
        publication_url: str,
        *,
        reserved_at: datetime,
    ) -> ControlObservation:
        if (
            not self.permits_target(request)
            or reserved_at.utcoffset() is None
            or any(character.isspace() or ord(character) < 32 for character in publication_url)
        ):
            return _observation(request)
        try:
            parsed = urlsplit(publication_url)
        except ValueError:
            return _observation(request)
        if parsed.scheme != "https" or parsed.netloc.lower() not in _HOSTS:
            return _observation(request)
        match = _PERMALINK.fullmatch(parsed.path)
        if match is None or match[1].casefold() != self._account.community_name.casefold():
            return _observation(request)
        return await self._verify(request, f"t3_{match[2]}", reserved_at=reserved_at)

    async def _verify(
        self,
        request: RedditRequest,
        fullname: str | None,
        *,
        reserved_at: datetime | None = None,
    ) -> ControlObservation:
        prior = (
            _reference_prefix(request.attempt_id) + fullname
            if fullname is not None and reserved_at is None
            else None
        )
        try:
            data = self._data(request)
            if fullname is not None:
                data["post_id"] = fullname
            if reserved_at is not None:
                data["reserved_at"] = reserved_at.astimezone(UTC).isoformat()
            reply = await self._exchange("lookup", data)
        except RedditError as error:
            return _observation(request, reference=prior, retry_at=error.retry_at)
        except (CredentialUnavailable, ExternalRequestError, SQLAlchemyError, ValueError):
            return _observation(request, reference=prior)
        confirmed = _fullname(reply.get("post_id"))
        published = _published_at(reply.get("published_at"))
        if (
            reply.get("state") != "published"
            or confirmed is None
            or (fullname is not None and fullname != confirmed)
            or published is None
            or (
                reserved_at is not None
                and not reserved_at.replace(microsecond=0)
                <= published
                <= reserved_at + _URL_EVIDENCE_WINDOW
            )
        ):
            return _observation(request, reference=prior)
        return ControlObservation(
            state="published",
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            provider_reference=_reference_prefix(request.attempt_id) + confirmed,
            provider_post_id=confirmed,
            published_at=published,
        )
