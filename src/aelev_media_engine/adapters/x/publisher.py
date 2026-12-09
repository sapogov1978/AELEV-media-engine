"""Публикация в X и проверка поста по его идентификатору."""

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from unicodedata import normalize
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from twitter_text import extract_urls_with_indices  # type: ignore[import-untyped]

from aelev_media_engine.adapters.x.account import XAccount, access_reference
from aelev_media_engine.adapters.x.formatting import render_x_text, validate_control_text
from aelev_media_engine.adapters.x.transport import XTransport, rate_reset, valid_id
from aelev_media_engine.editorial.image_api import DraftImageView, image_view
from aelev_media_engine.editorial.image_storage import ImageStorage, ImageStorageUnavailable
from aelev_media_engine.editorial.images import MAX_IMAGE_BYTES, read_image
from aelev_media_engine.editorial.models import DraftImage
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import (
    ACCOUNT_RETRY_DELAY,
    ControlDeliveryRequest,
    ControlObservation,
    ControlRejection,
    ControlState,
    DeliveryRefused,
)
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse

type XRequest = ControlDeliveryRequest | AutomaticDeliveryRequest
logger = logging.getLogger(__name__)
_SHORT_URL = re.compile(r"https://t\.co/[A-Za-z0-9]+")
_MEDIA_KEY = re.compile(r"[1-9][0-9]{0,4}_[1-9][0-9]{0,19}")
_REJECTIONS: dict[int, ControlRejection] = {
    400: "invalid_post",
    401: "authentication",
    402: "payment_required",
    403: "permission",
    422: "invalid_post",
}
_RECEIPT = re.compile(r"([1-9][0-9]{0,19}):(-|[1-9][0-9]{0,4}_[1-9][0-9]{0,19})")
_DELIVERY_ERRORS = (
    ExternalRequestError,
    CredentialUnavailable,
    SQLAlchemyError,
    ImageStorageUnavailable,
)


def _data(response: ExternalResponse, status_codes: tuple[int, ...]) -> dict[str, object]:
    if response.status_code not in status_codes:
        return {}
    try:
        body = json.loads(response.body)
    except (ValueError, RecursionError):
        return {}
    data = body.get("data") if isinstance(body, dict) else None
    return data if isinstance(data, dict) else {}


def _observation(
    request: XRequest,
    state: ControlState = "unknown",
    reference: str | None = None,
    *,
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


def _text(request: XRequest) -> str:
    if isinstance(request, AutomaticDeliveryRequest):
        if request.source_attribution == "forward":
            raise ValueError("Для поста в X нужна ссылка на источник")
        return render_x_text(
            request.title, request.text, request.source_url, request.editorial_tag, request.tags
        )
    return validate_control_text(request.title, request.text)


def _same_link(original: str, expanded: str) -> bool:
    # X can add a protocol to a bare domain and "/" to a domain with no path.
    try:
        source = urlsplit(original if "://" in original else "//" + original)
        target = urlsplit(expanded)
    except ValueError:
        return False
    return (
        target.scheme in {"http", "https"}
        and (not source.scheme or target.scheme == source.scheme)
        and source.netloc == target.netloc
        and (source.path or "/") == (target.path or "/")
        and (source.query, source.fragment) == (target.query, target.fragment)
    )


def _same_text(actual: str, expected: str) -> bool:
    actual = normalize("NFC", actual)
    if actual == expected:
        return True
    originals = extract_urls_with_indices(expected)
    expanded = extract_urls_with_indices(actual)
    if len(originals) != len(expanded):
        return False
    previous_original = previous_expanded = 0
    for source, target in zip(originals, expanded, strict=True):
        source_begin, source_end = source["indices"]
        target_begin, target_end = target["indices"]
        if expected[previous_original:source_begin] != actual[
            previous_expanded:target_begin
        ] or not _same_link(source["url"], target["url"]):
            return False
        previous_original, previous_expanded = source_end, target_end
    return expected[previous_original:] == actual[previous_expanded:]


def _matches_text(
    data: dict[str, object], expected: str, media_key: str | None, photo_url: str
) -> bool:
    actual = data.get("text")
    if not isinstance(actual, str):
        return False
    entities = data.get("entities", {})
    if not isinstance(entities, dict):
        return False
    urls = entities.get("urls", [])
    if not isinstance(urls, list):
        return False
    replacements: dict[str, str] = {}
    media_urls = set()
    for entity in urls:
        if not isinstance(entity, dict):
            return False
        url, expanded = entity.get("url"), entity.get("expanded_url")
        if not isinstance(url, str) or not isinstance(expanded, str):
            return False
        if media_key and (entity.get("media_key") == media_key or expanded == photo_url):
            media_urls.add(url)
        if url in replacements and replacements[url] != expanded:
            return False
        replacements[url] = expanded
    expanded_text = _SHORT_URL.sub(lambda match: replacements.get(match[0], match[0]), actual)
    if _same_text(expanded_text, expected):
        return True
    if media_key:
        # X can append a t.co URL for native media without an entry in entities.urls.
        preceding, separator, last = actual.rpartition(" ")
        if (
            separator
            and _SHORT_URL.fullmatch(last)
            and (last in media_urls or last not in replacements)
        ):
            expanded_text = _SHORT_URL.sub(
                lambda match: replacements.get(match[0], match[0]), preceding
            )
            return _same_text(expanded_text, expected)
    return False


def _published_at(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value)
        return when if when.utcoffset() is not None else None
    except ValueError:
        return None


class XPublisher:
    def __init__(
        self,
        account: XAccount,
        vault: CredentialVault,
        sessions: async_sessionmaker[AsyncSession],
        image_storage: ImageStorage | None = None,
    ) -> None:
        self._account = account
        self._vault = vault
        self._sessions = sessions
        self._storage = image_storage
        self._transport = XTransport(vault, sessions)

    def permits_target(self, request: XRequest) -> bool:
        return (
            request.destination_url == self._account.account_url
            and request.credential_ref == str(self._account.credential_id)
        )

    def supports_content(self, request: XRequest) -> bool:
        try:
            _text(request)
        except ValueError:
            return False
        image = request.image if isinstance(request, AutomaticDeliveryRequest) else None
        return image is None or (
            self._storage is not None
            and image.media_type in {"image/jpeg", "image/png"}
            and 0 < image.size <= MAX_IMAGE_BYTES
        )

    async def _create_post(
        self, text: str, media_id: str | None, *, attempt_id: UUID
    ) -> ExternalResponse:
        credential = await access_reference(self._account, self._vault, self._sessions)
        # X does not document Idempotency-Key on this endpoint. The durable queue owns retries.
        return await self._transport.create(credential, text, media_id)

    async def _get_post(self, post_id: str) -> ExternalResponse:
        credential = await access_reference(self._account, self._vault, self._sessions)
        return await self._transport.get(credential, post_id)

    async def _upload_photo(self, image: DraftImageView) -> tuple[str, str] | None:
        if self._storage is None:
            return None
        async with self._sessions() as session:
            record = await session.get(DraftImage, image.id)
        if record is None or image_view(record) != image:
            return None
        photo = await read_image(self._storage, record)
        credential = await access_reference(self._account, self._vault, self._sessions, media=True)
        response = await self._transport.upload(credential, photo)
        if rejection := _REJECTIONS.get(response.status_code):
            raise DeliveryRefused(rejection)
        if response.status_code == 429:
            delay = rate_reset(response.headers, datetime.now(UTC))
            raise DeliveryRefused("rate_limited", datetime.fromtimestamp(delay, UTC))
        result = _data(response, (200, 201))
        media_id, media_key = result.get("id"), result.get("media_key")
        if not isinstance(media_id, str) or not valid_id(media_id):
            return None
        if (
            not isinstance(media_key, str)
            or not _MEDIA_KEY.fullmatch(media_key)
            or media_key.split("_")[1] != media_id
        ):
            return None
        processing = result.get("processing_info")
        if processing is not None and (
            not isinstance(processing, dict) or processing.get("state") != "succeeded"
        ):
            return None
        return media_id, media_key

    async def publish(self, request: XRequest) -> ControlObservation:
        if not self.permits_target(request) or not self.supports_content(request):
            return _observation(request)
        try:
            image = request.image if isinstance(request, AutomaticDeliveryRequest) else None
            media = None
            if image is not None:
                try:
                    media = await self._upload_photo(image)
                except CredentialUnavailable:
                    raise DeliveryRefused("credential_unavailable") from None
                except _DELIVERY_ERRORS:
                    raise DeliveryRefused("temporary_failure") from None
                if media is None:
                    raise DeliveryRefused("temporary_failure")
            response = await self._create_post(
                _text(request), media[0] if media else None, attempt_id=request.attempt_id
            )
        except DeliveryRefused as error:
            return _observation(request, "absent", rejection=error.reason, retry_at=error.retry_at)
        except CredentialUnavailable:
            return _observation(request, "absent", rejection="credential_unavailable")
        except _DELIVERY_ERRORS as error:
            if isinstance(request, ControlDeliveryRequest):
                reason = (
                    error.code if isinstance(error, ExternalRequestError) else type(error).__name__
                )
                logger.warning("Контрольная отправка X %s: %s", request.attempt_id, reason)
            return _observation(request)
        if isinstance(request, ControlDeliveryRequest) and response.status_code != 201:
            logger.warning(
                "Контрольная отправка X %s: HTTP %d", request.attempt_id, response.status_code
            )
        if rejection := _REJECTIONS.get(response.status_code):
            return _observation(request, "absent", rejection=rejection)
        if response.status_code == 429:
            reset = rate_reset(response.headers, datetime.now(UTC))
            return _observation(
                request,
                "absent",
                rejection="rate_limited",
                retry_at=datetime.fromtimestamp(reset, UTC),
            )
        post_id = _data(response, (201,)).get("id")
        if not isinstance(post_id, str) or not valid_id(post_id):
            return _observation(request)
        receipt = f"x:v1:{request.attempt_id}:{post_id}:{media[1] if media else '-'}"
        return _observation(request, "accepted", receipt)

    async def lookup(self, request: XRequest, provider_reference: str | None) -> ControlObservation:
        if not self.permits_target(request) or not provider_reference:
            return _observation(request)
        rate_prefix = f"x:rate:{request.attempt_id}:"
        if provider_reference.startswith(rate_prefix):
            reset = provider_reference[len(rate_prefix) :]
            if not (reset.isascii() and reset.isdecimal() and len(reset) <= 12):
                return _observation(request)
            if int(reset) > 253402300799:
                return _observation(request)
            retry_at = datetime.fromtimestamp(int(reset), UTC)
            if datetime.now(UTC) >= retry_at:
                return _observation(request, "absent", provider_reference)
            return _observation(request, reference=provider_reference, retry_at=retry_at)
        prefix = f"x:v1:{request.attempt_id}:"
        if not provider_reference.startswith(prefix):
            return _observation(request)
        match = _RECEIPT.fullmatch(provider_reference[len(prefix) :])
        if not match:
            return _observation(request)
        return await self._verify(
            request, match[1], None if match[2] == "-" else match[2], provider_reference
        )

    async def verify_publication_url(
        self, request: AutomaticDeliveryRequest, publication_url: str, *, reserved_at: datetime
    ) -> ControlObservation:
        target = f"{self._account.account_url}/status/"
        if (
            not self.permits_target(request)
            or request.image is not None
            or reserved_at.utcoffset() is None
            or not publication_url.startswith(target)
            or not valid_id(post_id := publication_url[len(target) :])
        ):
            return _observation(request)
        return await self._verify(
            request, post_id, None, f"x:v1:{request.attempt_id}:{post_id}:-", reserved_at
        )

    async def _verify(
        self,
        request: XRequest,
        post_id: str,
        media_key: str | None,
        reference: str,
        reserved_at: datetime | None = None,
    ) -> ControlObservation:
        with_image = isinstance(request, AutomaticDeliveryRequest) and request.image is not None
        if with_image != (media_key is not None):
            return _observation(request)
        try:
            expected = _text(request)
            response = await self._get_post(post_id)
        except (*_DELIVERY_ERRORS, ValueError):
            return _observation(request)
        if response.status_code == 402 and isinstance(request, AutomaticDeliveryRequest):
            return _observation(
                request, reference=reference, retry_at=datetime.now(UTC) + ACCOUNT_RETRY_DELAY
            )
        if response.status_code == 429:
            reset = rate_reset(response.headers, datetime.now(UTC))
            return _observation(
                request, reference=reference, retry_at=datetime.fromtimestamp(reset, UTC)
            )
        data = _data(response, (200,))
        if data.get("id") != post_id or data.get("author_id") != self._account.user_id:
            return _observation(request)
        attachments = data.get("attachments", {})
        if (
            not isinstance(attachments, dict)
            or attachments.get("media_keys", []) != ([media_key] if media_key else [])
            or attachments.get("poll_ids")
        ):
            return _observation(request)
        when = _published_at(data.get("created_at"))
        photo_url = f"{self._account.account_url}/status/{post_id}/photo/1"
        if when is None or not _matches_text(data, expected, media_key, photo_url):
            return _observation(request)
        if reserved_at is not None and not reserved_at.replace(
            microsecond=0
        ) <= when <= reserved_at + timedelta(seconds=60):
            return _observation(request)
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="published",
            provider_reference=reference,
            provider_post_id=post_id,
            published_at=when,
        )
