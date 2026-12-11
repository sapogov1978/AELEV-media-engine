import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID

from pydantic import JsonValue, SecretStr
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.linkedin.account import LINKEDIN_ADAPTER_KEY, LinkedInAccount
from aelev_media_engine.adapters.linkedin.formatting import (
    commentary_matches,
    encode_commentary,
    render_publication,
    validate_control,
)
from aelev_media_engine.adapters.linkedin.transport import linkedin_request, linkedin_upload
from aelev_media_engine.editorial.image_api import DraftImageView, image_view
from aelev_media_engine.editorial.image_storage import ImageStorage, ImageStorageUnavailable
from aelev_media_engine.editorial.images import IMAGE_MEDIA_TYPES, MAX_IMAGE_BYTES, read_image
from aelev_media_engine.editorial.models import DraftImage
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.automatic_models import AutomaticDeliveryAttempt
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import (
    ControlDeliveryRequest,
    ControlObservation,
    ControlRejection,
    ControlState,
    DeliveryRefused,
)
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse

type LinkedInRequest = ControlDeliveryRequest | AutomaticDeliveryRequest

_POST_ID = re.compile(r"urn:li:(?:ugcPost|share):[1-9][0-9]{0,19}")
_IMAGE_ID = re.compile(r"urn:li:image:([A-Za-z0-9_-]{1,120})")
_PUBLIC_POST_PATH = re.compile(r"/feed/update/(urn:li:(?:ugcPost|share):[1-9][0-9]{0,19})/?")
_PUBLIC_POST_HOSTS = {"www.linkedin.com", "linkedin.com"}
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MANUAL_PROOF_WINDOW = timedelta(seconds=60)
_MEDIA_PREPARATION_TIMEOUT = 12.0


def linkedin_publication_receipt(
    attempt_id: UUID, provider_reference: str | None
) -> tuple[str, str | None] | None:
    prefix = f"linkedin:v1:{attempt_id}:"
    if provider_reference is None or not provider_reference.startswith(prefix):
        return None
    post_id, separator, image_id = provider_reference.removeprefix(prefix).partition("|")
    if not separator or _POST_ID.fullmatch(post_id) is None:
        return None
    if image_id == "-":
        return post_id, None
    if _IMAGE_ID.fullmatch(image_id):
        return post_id, image_id
    return None


def _reference(request: LinkedInRequest, post_id: str, image_id: str | None) -> str:
    return f"linkedin:v1:{request.attempt_id}:{post_id}|{image_id or '-'}"


def _observation(
    request: LinkedInRequest,
    state: ControlState = "unknown",
    reference: str | None = None,
    *,
    rejection: ControlRejection | None = None,
    retry_at: datetime | None = None,
) -> ControlObservation:
    return ControlObservation(
        attempt_id=request.attempt_id,
        destination_url=request.destination_url,
        state=state,
        provider_reference=reference,
        rejection=rejection,
        retry_at=retry_at,
    )


def _retry_at(response: ExternalResponse) -> datetime | None:
    header = response.headers.get("retry-after", "")
    now = utc_now()
    if 0 < len(header) <= 8 and header.isascii() and header.isdecimal():
        return now + timedelta(seconds=max(1, int(header)))
    if 0 < len(header) <= 64:
        try:
            date = parsedate_to_datetime(header)
        except (TypeError, ValueError, OverflowError):
            return None
        if date.utcoffset() is not None:
            return max(now + timedelta(seconds=1), date.astimezone(UTC))
    return None


def _status_rejection(status: int) -> ControlRejection | None:
    # Только явный ответ об отказе разрешает новую попытку после POST.
    match status:
        case 400 | 422:
            return "invalid_post"
        case 401:
            return "authentication"
        case 402:
            return "payment_required"
        case 403:
            return "permission"
        case 429:
            return "rate_limited"
        case _:
            return None


def _request_rejection(error: ExternalRequestError) -> ControlRejection | None:
    if error.code == "credential_unavailable":
        return "credential_unavailable"
    if error.code == "invalid_publication_request":
        return "invalid_post"
    return None


def _commentary(request: LinkedInRequest) -> str:
    plain = (
        render_publication(request)
        if isinstance(request, AutomaticDeliveryRequest)
        else validate_control(request.title, request.text)
    )
    return encode_commentary(plain)


def _photo_supported(image: DraftImageView) -> bool:
    return image.media_type in IMAGE_MEDIA_TYPES.values() and 0 < image.size <= MAX_IMAGE_BYTES


def _read_object(response: ExternalResponse) -> dict[str, JsonValue]:
    try:
        value: JsonValue = json.loads(response.body)
    except (UnicodeError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _post_time(value: object) -> datetime | None:
    if type(value) is not int or value <= 0:
        return None
    try:
        return _EPOCH + timedelta(milliseconds=value)
    except OverflowError:
        return None


def _post_id_from_url(value: str) -> str | None:
    if len(value) > 2048 or any(ord(char) <= 32 for char in value):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.netloc.lower() not in _PUBLIC_POST_HOSTS:
        return None
    match = _PUBLIC_POST_PATH.fullmatch(unquote(parsed.path))
    return None if match is None else match[1]


class LinkedInPublisher:
    def __init__(
        self,
        account: LinkedInAccount,
        vault: CredentialVault,
        sessions: async_sessionmaker[AsyncSession],
        image_storage: ImageStorage | None,
    ) -> None:
        self._account = account
        self._vault = vault
        self._sessions = sessions
        self._image_storage = image_storage

    def permits_target(self, request: LinkedInRequest) -> bool:
        return request.destination_url == self._account.organization_url and (
            request.credential_ref == str(self._account.credential_id)
        )

    def supports_content(self, request: LinkedInRequest) -> bool:
        try:
            _commentary(request)
        except ValueError:
            return False
        return (
            not isinstance(request, AutomaticDeliveryRequest)
            or request.image is None
            or (self._image_storage is not None and _photo_supported(request.image))
        )

    async def _token(self) -> SecretStr:
        async with self._sessions() as session:
            return await self._vault.resolve(
                session, self._account.credential_id, self._account.scope
            )

    async def _load_photo(self, image: DraftImageView) -> bytes:
        if not _photo_supported(image):
            raise DeliveryRefused("invalid_post")
        if self._image_storage is None:
            raise DeliveryRefused("temporary_failure")
        async with self._sessions() as session:
            record = await session.get(DraftImage, image.id)
        if record is None or image_view(record) != image:
            raise DeliveryRefused("invalid_post")
        return await read_image(self._image_storage, record)

    async def _reserved_attempt(
        self, session: AsyncSession, request: AutomaticDeliveryRequest, *, lock: bool = False
    ) -> AutomaticDeliveryAttempt:
        attempt = await session.get(
            AutomaticDeliveryAttempt, request.attempt_id, with_for_update=lock
        )
        image = request.image
        if (
            attempt is None
            or attempt.state != "reserved"
            or attempt.adapter_key != LINKEDIN_ADAPTER_KEY
            or attempt.destination_id != request.destination_id
            or attempt.destination_url != request.destination_url
            or attempt.request_snapshot.get("credential_ref") != request.credential_ref
            or image is None
            or attempt.request_snapshot.get("image") != image.model_dump(mode="json")
        ):
            raise DeliveryRefused("temporary_failure")
        return attempt

    async def _check_and_save_prepared_media(
        self,
        request: AutomaticDeliveryRequest,
        send_number: int,
        previous: str | None,
        image_id: str | None,
    ) -> None:
        async with self._sessions.begin() as session:
            attempt = await self._reserved_attempt(session, request, lock=True)
            if attempt.send_number != send_number or attempt.prepared_media_reference != previous:
                raise DeliveryRefused("temporary_failure")
            if previous != image_id:
                attempt.prepared_media_reference = image_id

    @staticmethod
    def _require_media_success(response: ExternalResponse) -> None:
        if not 200 <= response.status_code < 300:
            raise DeliveryRefused(
                _status_rejection(response.status_code) or "temporary_failure",
                _retry_at(response),
            )

    async def _upload_photo(self, image: DraftImageView, token: SecretStr) -> str:
        content = await self._load_photo(image)
        created = await linkedin_request(
            "POST",
            "/rest/images?action=initializeUpload",
            token,
            data={"initializeUploadRequest": {"owner": self._account.author}},
        )
        self._require_media_success(created)
        value = _read_object(created).get("value")
        if not isinstance(value, dict):
            raise DeliveryRefused("temporary_failure")
        image_id, url = value.get("image"), value.get("uploadUrl")
        expires_at = _post_time(value.get("uploadUrlExpiresAt"))
        match = _IMAGE_ID.fullmatch(image_id) if isinstance(image_id, str) else None
        if (
            not isinstance(image_id, str)
            or match is None
            or not isinstance(url, str)
            or urlsplit(url).path != f"/dms-uploads/{match[1]}/uploaded-image/0"
            or expires_at is None
            or expires_at <= utc_now()
        ):
            raise DeliveryRefused("temporary_failure")
        upload = await linkedin_upload(url, token, content, image.media_type)
        self._require_media_success(upload)
        return image_id

    async def _prepare_photo(
        self, request: AutomaticDeliveryRequest, image: DraftImageView, token: SecretStr
    ) -> tuple[int, str]:
        if not _photo_supported(image):
            raise DeliveryRefused("invalid_post")
        async with self._sessions() as session:
            attempt = await self._reserved_attempt(session, request)
            send_number = attempt.send_number
            image_id = attempt.prepared_media_reference
        previously_uploaded = image_id is not None
        if image_id is None:
            image_id = await self._upload_photo(image, token)
            await self._check_and_save_prepared_media(request, send_number, None, image_id)
        elif _IMAGE_ID.fullmatch(image_id) is None:
            raise DeliveryRefused("temporary_failure")

        while True:
            status = await linkedin_request(
                "GET", f"/rest/images/{quote(image_id, safe='')}", token
            )
            if status.status_code == 404 and previously_uploaded:
                # После новой загрузки API может ещё не видеть изображение.
                await self._check_and_save_prepared_media(request, send_number, image_id, None)
            self._require_media_success(status)
            asset = _read_object(status)
            if asset.get("id") != image_id or asset.get("owner") != self._account.author:
                raise DeliveryRefused("temporary_failure")
            if asset.get("status") == "AVAILABLE":
                return send_number, image_id
            if asset.get("status") == "PROCESSING_FAILED":
                await self._check_and_save_prepared_media(request, send_number, image_id, None)
                raise DeliveryRefused("temporary_failure")
            if asset.get("status") not in ("PROCESSING", "WAITING_UPLOAD"):
                raise DeliveryRefused("temporary_failure")
            await asyncio.sleep(1)

    async def publish(self, request: LinkedInRequest) -> ControlObservation:
        if not self.permits_target(request):
            return _observation(request)
        try:
            text = _commentary(request)
        except ValueError:
            return _observation(request, "absent", rejection="invalid_post")
        try:
            async with asyncio.timeout(_MEDIA_PREPARATION_TIMEOUT):
                token = await self._token()
                image_id = None
                if isinstance(request, AutomaticDeliveryRequest) and request.image is not None:
                    send_number, image_id = await self._prepare_photo(request, request.image, token)
                    token = await self._token()
                    await self._check_and_save_prepared_media(
                        request, send_number, image_id, image_id
                    )
        except DeliveryRefused as error:
            return _observation(request, "absent", rejection=error.reason, retry_at=error.retry_at)
        except CredentialUnavailable:
            return _observation(request, "absent", rejection="credential_unavailable")
        except ExternalRequestError as error:
            return _observation(
                request, "absent", rejection=_request_rejection(error) or "temporary_failure"
            )
        except (ImageStorageUnavailable, OSError, SQLAlchemyError, TimeoutError, ValueError):
            return _observation(request, "absent", rejection="temporary_failure")

        data: dict[str, JsonValue] = {
            "author": self._account.author,
            "commentary": text,
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "lifecycleState": "PUBLISHED",
            "visibility": "PUBLIC",
            "isReshareDisabledByAuthor": False,
        }
        if image_id is not None:
            data["content"] = {"media": {"id": image_id}}
        try:
            sent = await linkedin_request("POST", "/rest/posts", token, data=data)
        except ExternalRequestError as error:
            reason = _request_rejection(error)
            if reason is None:
                return _observation(request)
            return _observation(request, "absent", rejection=reason)
        if sent.status_code != 201:
            reason = _status_rejection(sent.status_code)
            if reason is not None:
                return _observation(request, "absent", rejection=reason, retry_at=_retry_at(sent))
            return _observation(request, retry_at=_retry_at(sent))
        post_id = sent.headers.get("x-restli-id", "")
        if _POST_ID.fullmatch(post_id) is None:
            return _observation(request)
        return _observation(request, "accepted", _reference(request, post_id, image_id))

    async def lookup(
        self, request: LinkedInRequest, provider_reference: str | None
    ) -> ControlObservation:
        if not self.permits_target(request):
            return _observation(request)
        receipt = linkedin_publication_receipt(request.attempt_id, provider_reference)
        if receipt is None:
            return _observation(request)
        post_id, image_id = receipt
        has_image = isinstance(request, AutomaticDeliveryRequest) and request.image is not None
        if has_image != (image_id is not None):
            return _observation(request)
        return await self._verify(request, post_id, image_id)

    async def verify_publication_url(
        self, request: AutomaticDeliveryRequest, publication_url: str, *, reserved_at: datetime
    ) -> ControlObservation:
        if not self.permits_target(request) or request.image is not None:
            return _observation(request)
        post_id = _post_id_from_url(publication_url)
        if post_id is None or reserved_at.utcoffset() is None:
            return _observation(request)
        earliest = reserved_at - timedelta(microseconds=reserved_at.microsecond % 1_000)
        return await self._verify(
            request, post_id, None, period=(earliest, reserved_at + _MANUAL_PROOF_WINDOW)
        )

    async def _verify(
        self,
        request: LinkedInRequest,
        post_id: str,
        image_id: str | None,
        *,
        period: tuple[datetime, datetime] | None = None,
    ) -> ControlObservation:
        reference = _reference(request, post_id, image_id)
        unknown_reference = reference if period is None else None
        try:
            expected = _commentary(request)
            response = await linkedin_request(
                "GET", f"/rest/posts/{quote(post_id, safe='')}", await self._token()
            )
        except (CredentialUnavailable, ExternalRequestError, OSError, SQLAlchemyError, ValueError):
            return _observation(request, reference=unknown_reference)
        if response.status_code != 200:
            return _observation(request, reference=unknown_reference, retry_at=_retry_at(response))
        post = _read_object(response)
        published_at = _post_time(post.get("publishedAt"))
        distribution = post.get("distribution")
        if (
            published_at is None
            or (period is not None and not period[0] <= published_at <= period[1])
            or post.get("id") != post_id
            or post.get("author") != self._account.author
            or post.get("lifecycleState") != "PUBLISHED"
            or post.get("visibility") != "PUBLIC"
            or not isinstance(distribution, dict)
            or distribution.get("feedDistribution") != "MAIN_FEED"
            or distribution.get("targetEntities") not in (None, [])
            or not commentary_matches(post.get("commentary"), expected)
        ):
            return _observation(request, reference=unknown_reference)
        content = post.get("content")
        if image_id is None:
            if content not in (None, {}):
                return _observation(request, reference=unknown_reference)
        else:
            media = content.get("media") if isinstance(content, dict) else None
            if not isinstance(media, dict) or media.get("id") != image_id:
                return _observation(request, reference=unknown_reference)
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="published",
            provider_reference=reference,
            provider_post_id=post_id,
            published_at=published_at,
        )
