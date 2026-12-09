import asyncio
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.threads import transport
from aelev_media_engine.adapters.threads.account import (
    ThreadsAccount,
    access_token,
    normalize_destination,
    profile_url,
)
from aelev_media_engine.adapters.threads.formatting import ThreadsRequest, publication_text
from aelev_media_engine.editorial.image_api import image_view
from aelev_media_engine.editorial.image_storage import (
    ImageStorage,
    ImageStorageUnavailable,
    TemporaryImageAccess,
)
from aelev_media_engine.editorial.models import DraftImage
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import (
    ControlObservation,
    ControlRejection,
    ControlState,
    DeliveryRefused,
)
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse

_RECEIPT = re.compile(r"(post|container):([1-9][0-9]{0,23})", re.ASCII)
_POST_FIELDS = {"fields": "id,owner,username,text,media_type,permalink,timestamp"}
_IMAGE_TYPES = {"image/jpeg", "image/png"}
_POST_PATH = re.compile(r"(/@[A-Za-z0-9_.]{1,30})/post/([A-Za-z0-9_-]{1,64})/?", re.ASCII)


def _observation(
    request: ThreadsRequest,
    state: ControlState = "unknown",
    reference: str | None = None,
    *,
    rejection: ControlRejection | None = None,
    post: str | None = None,
    timestamp: datetime | None = None,
    retry_at: datetime | None = None,
) -> ControlObservation:
    return ControlObservation(
        attempt_id=request.attempt_id,
        destination_url=request.destination_url,
        state=state,
        provider_reference=reference,
        rejection=rejection,
        provider_post_id=post,
        published_at=timestamp,
        retry_at=retry_at,
    )


def _reject_response(response: ExternalResponse, *, before_publish: bool) -> None:
    error = transport.json_object(response).get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if response.status_code == 429 or code in (4, 17, 32, 613):
        retry = response.headers.get("retry-after", "")
        next_check = (
            utc_now() + timedelta(seconds=min(int(retry), 86400))
            if re.fullmatch(r"[0-9]{1,9}", retry)
            else None
        )
        raise DeliveryRefused("rate_limited", next_check)
    if response.status_code == 401 or code == 190:
        raise DeliveryRefused("authentication")
    if response.status_code == 403 or code in (10, 200):
        raise DeliveryRefused("permission")
    if before_publish and not 200 <= response.status_code < 300:
        raise DeliveryRefused(
            "invalid_post" if response.status_code == 400 and code == 100 else "temporary_failure"
        )


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value)
        return result.astimezone(UTC) if result.utcoffset() is not None else None
    except ValueError:
        return None


class ThreadsPublisher:
    def __init__(
        self,
        account: ThreadsAccount,
        vault: CredentialVault,
        sessions: async_sessionmaker[AsyncSession],
        storage: ImageStorage | None,
    ) -> None:
        self.account = account
        self.vault = vault
        self.sessions = sessions
        self.storage = storage

    async def authorized_token(self) -> SecretStr:
        return await access_token(self.account, self.vault, self.sessions)

    def permits_target(self, request: ThreadsRequest) -> bool:
        return (
            request.destination_url == self.account.account_url
            and request.credential_ref == str(self.account.credential_id)
        )

    def supports_content(self, request: ThreadsRequest) -> bool:
        try:
            publication_text(request)
        except ValueError:
            return False
        image = request.image if isinstance(request, AutomaticDeliveryRequest) else None
        return image is None or (
            isinstance(self.storage, TemporaryImageAccess)
            and image.media_type in _IMAGE_TYPES
            and 0 < image.size <= 8_000_000
        )

    async def _image_url(self, request: AutomaticDeliveryRequest) -> str:
        if request.image is None or not isinstance(self.storage, TemporaryImageAccess):
            raise DeliveryRefused("invalid_post")
        async with self.sessions() as session:
            image = await session.get(DraftImage, request.image.id)
        if image is None or image_view(image) != request.image:
            raise DeliveryRefused("invalid_post")
        return await self.storage.signed_read_url(image.object_key)

    async def _wait_for_image(self, token: SecretStr, container: str) -> None:
        for delay in (0, 1, 3):
            await asyncio.sleep(delay)
            response = await transport.request(
                transport.VERSION + f"/{container}", token=token, params={"fields": "status"}
            )
            _reject_response(response, before_publish=True)
            body = transport.json_object(response)
            if body.get("id") != container:
                break
            if body.get("status") == "FINISHED":
                return
            if body.get("status") == "ERROR":
                raise DeliveryRefused("invalid_post")
        raise DeliveryRefused("temporary_failure")

    async def publish(self, request: ThreadsRequest) -> ControlObservation:
        if not self.permits_target(request) or not self.supports_content(request):
            return _observation(request, "absent", rejection="invalid_post")
        form = {"media_type": "TEXT", "text": publication_text(request)}
        try:
            async with asyncio.timeout(12):
                token = await self.authorized_token()
                if isinstance(request, AutomaticDeliveryRequest) and request.image is not None:
                    form.update(media_type="IMAGE", image_url=await self._image_url(request))
                result = await transport.request(
                    transport.VERSION + f"/{self.account.user_id}/threads", token=token, form=form
                )
                _reject_response(result, before_publish=True)
                container = transport.identifier(transport.json_object(result).get("id"))
                if container is None:
                    raise DeliveryRefused("temporary_failure")
                if form["media_type"] == "IMAGE":
                    await self._wait_for_image(token, container)
        except CredentialUnavailable:
            return _observation(request, "absent", rejection="credential_unavailable")
        except DeliveryRefused as error:
            return _observation(request, "absent", rejection=error.reason, retry_at=error.retry_at)
        except (ImageStorageUnavailable, ExternalRequestError, TimeoutError):
            return _observation(request, "absent", rejection="temporary_failure")

        prefix = f"threads:v1:{request.attempt_id}:"
        reference = prefix + f"container:{container}"
        try:
            async with asyncio.timeout(6):
                result = await transport.request(
                    transport.VERSION + f"/{self.account.user_id}/threads_publish",
                    token=token,
                    form={"creation_id": container},
                )
            _reject_response(result, before_publish=False)
        except DeliveryRefused as error:
            return _observation(request, "absent", rejection=error.reason, retry_at=error.retry_at)
        except (ExternalRequestError, TimeoutError):
            return _observation(request, reference=reference)
        post = transport.identifier(transport.json_object(result).get("id"))
        if 200 <= result.status_code < 300 and post:
            return _observation(request, "accepted", prefix + f"post:{post}")
        return _observation(request, reference=reference)

    async def lookup(
        self, request: ThreadsRequest, provider_reference: str | None
    ) -> ControlObservation:
        prefix = f"threads:v1:{request.attempt_id}:"
        if (
            not self.permits_target(request)
            or not provider_reference
            or not provider_reference.startswith(prefix)
        ):
            return _observation(request)
        resource = _RECEIPT.fullmatch(provider_reference[len(prefix) :])
        if resource is None:
            return _observation(request)
        kind, identifier = resource[1], resource[2]
        try:
            token = await self.authorized_token()
            response = await transport.request(
                transport.VERSION + f"/{identifier}",
                token=token,
                params=_POST_FIELDS if kind == "post" else {"fields": "status"},
            )
        except (CredentialUnavailable, ExternalRequestError):
            return _observation(request, reference=provider_reference)
        body = transport.json_object(response)
        found = transport.identifier(body.get("id"))
        if response.status_code != 200 or found is None or found != identifier:
            return _observation(request, reference=provider_reference)
        if kind == "post":
            return self._verify(request, body, provider_reference, found)
        status = body.get("status")
        if status == "PUBLISHED":
            return _observation(request, "published", provider_reference)
        if status in ("ERROR", "EXPIRED"):
            return _observation(request, "absent", provider_reference)
        return _observation(
            request, reference=provider_reference, retry_at=utc_now() + timedelta(minutes=1)
        )

    def _verify(
        self,
        request: ThreadsRequest,
        body: dict[str, object],
        reference: str,
        identifier: str,
        reserved_at: datetime | None = None,
    ) -> ControlObservation:
        owner = body.get("owner")
        username = body.get("username")
        expected_type = (
            "IMAGE"
            if isinstance(request, AutomaticDeliveryRequest) and request.image
            else "TEXT_POST"
        )
        timestamp = _timestamp(body.get("timestamp"))
        if (
            body.get("id") != identifier
            or not isinstance(owner, dict)
            or owner.get("id") != self.account.user_id
            or not isinstance(username, str)
            or profile_url(username.lower()) != self.account.account_url
            or body.get("media_type") != expected_type
            or body.get("text") != publication_text(request)
            or timestamp is None
            or (
                reserved_at is not None
                and not reserved_at.replace(microsecond=0)
                <= timestamp
                <= reserved_at + timedelta(minutes=1)
            )
        ):
            return _observation(request, reference=reference)
        return _observation(request, "published", reference, post=identifier, timestamp=timestamp)

    async def verify_publication_url(
        self, request: AutomaticDeliveryRequest, publication_url: str, *, reserved_at: datetime
    ) -> ControlObservation:
        shortcode = self._shortcode(publication_url)
        if (
            not shortcode
            or not self.permits_target(request)
            or request.image is not None
            or reserved_at.utcoffset() is None
        ):
            return _observation(request)
        try:
            token = await self.authorized_token()
            result = await transport.request(
                transport.VERSION + f"/{self.account.user_id}/threads",
                token=token,
                params={**_POST_FIELDS, "limit": "50"},
            )
        except (CredentialUnavailable, ExternalRequestError):
            return _observation(request)
        rows = transport.json_object(result).get("data")
        if result.status_code != 200 or not isinstance(rows, list):
            return _observation(request)
        for row in rows:
            if not isinstance(row, dict) or self._shortcode(row.get("permalink")) != shortcode:
                continue
            if identifier := transport.identifier(row.get("id")):
                reference = f"threads:v1:{request.attempt_id}:post:{identifier}"
                return self._verify(request, row, reference, identifier, reserved_at)
        return _observation(request)

    def _shortcode(self, url: object) -> str | None:
        if not isinstance(url, str):
            return None
        try:
            parsed = urlsplit(url)
        except ValueError:
            return None
        match = _POST_PATH.fullmatch(parsed.path)
        if (
            match
            and normalize_destination(f"{parsed.scheme}://{parsed.netloc}{match[1]}")
            == self.account.account_url
        ):
            return match[2]
        return None
