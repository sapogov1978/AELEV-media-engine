import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from unicodedata import normalize
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.facebook.account import FacebookAccount
from aelev_media_engine.adapters.facebook.formatting import render_publication, validate_control
from aelev_media_engine.adapters.facebook.transport import FacebookGraphError, facebook_graph
from aelev_media_engine.editorial.image_api import DraftImageView, image_view
from aelev_media_engine.editorial.image_storage import ImageStorage, ImageStorageUnavailable
from aelev_media_engine.editorial.images import IMAGE_MEDIA_TYPES, MAX_IMAGE_BYTES, read_image
from aelev_media_engine.editorial.models import DraftImage
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import (
    ControlDeliveryRequest,
    ControlObservation,
    ControlRejection,
    ControlState,
    DeliveryRefused,
)
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault
from aelev_media_engine.security.egress import ExternalRequestError

type FacebookRequest = ControlDeliveryRequest | AutomaticDeliveryRequest

_ID = r"[1-9][0-9]{0,29}"
_POST_ID = re.compile(rf"{_ID}_{_ID}")
_PHOTO_ID = re.compile(_ID)
_RECEIPT = re.compile(rf"({_ID}_{_ID}):({_ID}|-)")
_POST_URL_PATH = re.compile(r"/([A-Za-z0-9.]{1,100})/posts/([A-Za-z0-9]{1,160})/?")
_FACEBOOK_HOSTS = {"facebook.com", "www.facebook.com", "m.facebook.com"}
_POST_FIELDS = (
    "id,from{id},message,created_time,is_published,attachments{media_type,type,target{id}}"
)
_RATE_CODES = {4, 17, 32, 341, 613, 80001}
_URL_EVIDENCE_WINDOW = timedelta(seconds=60)


def facebook_publication_receipt(
    attempt_id: UUID, provider_reference: str | None
) -> tuple[str, str | None] | None:
    prefix = f"facebook:v1:{attempt_id}:"
    if provider_reference is None or not provider_reference.startswith(prefix):
        return None
    match = _RECEIPT.fullmatch(provider_reference.removeprefix(prefix))
    if match is None:
        return None
    return match[1], None if match[2] == "-" else match[2]


def _reference(request: FacebookRequest, post_id: str, photo_id: str | None) -> str:
    return f"facebook:v1:{request.attempt_id}:{post_id}:{photo_id or '-'}"


def _observation(
    request: FacebookRequest,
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


def _rejection(error: FacebookGraphError) -> ControlRejection | None:
    code = error.code
    if error.status_code >= 500:
        return None
    if error.status_code == 429 or code in _RATE_CODES:
        return "rate_limited"
    if error.transient or code in (1, 2, 506):
        return None
    if error.status_code == 401 or code in (102, 190, 459):
        return "authentication"
    if error.status_code == 402:
        return "payment_required"
    if (
        error.status_code == 403
        or code in (3, 10, 368)
        or (code is not None and 200 <= code <= 299)
    ):
        return "permission"
    if code in (100, 1609005) or error.status_code == 422:
        return "invalid_post"
    return None


def _text(request: FacebookRequest) -> str:
    if isinstance(request, AutomaticDeliveryRequest):
        return render_publication(request)
    return validate_control(request.title, request.text)


def _same_text(actual: object, expected: str) -> bool:
    return isinstance(actual, str) and normalize("NFC", actual.replace("\r\n", "\n")) == expected


def _already_published(post: Mapping[str, object], post_id: str, page_id: str) -> datetime | None:
    author = post.get("from")
    value = post.get("created_time")
    if (
        post.get("id") != post_id
        or not isinstance(author, dict)
        or author.get("id") != page_id
        or post.get("is_published") is not True
        or not isinstance(value, str)
    ):
        return None
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        return None
    return instant if instant.utcoffset() is not None else None


def _attachment_matches(post: Mapping[str, object], photo_id: str | None) -> bool:
    attachment = post.get("attachments", {})
    values = attachment.get("data", []) if isinstance(attachment, dict) else None
    if not isinstance(values, list) or any(not isinstance(item, dict) for item in values):
        return False
    if photo_id is None:
        return all(
            item.get("media_type") in (None, "link")
            and item.get("type") in (None, "link", "share")
            and (item.get("media_type") == "link" or item.get("type") in ("link", "share"))
            for item in values
        )
    if len(values) != 1:
        return False
    first = values[0]
    target = first.get("target")
    return (
        isinstance(target, dict)
        and target.get("id") == photo_id
        and first.get("media_type") in (None, "photo")
        and first.get("type") in (None, "photo")
        and (first.get("media_type") == "photo" or first.get("type") == "photo")
    )


def _permalink_key(url: object) -> tuple[str, str, str] | None:
    if not isinstance(url, str) or any(ord(character) < 32 for character in url):
        return None
    try:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc.lower() not in _FACEBOOK_HOSTS:
            return None
        if match := _POST_URL_PATH.fullmatch(parsed.path):
            return ("posts", match[1].lower(), match[2])
        if parsed.path in ("/story.php", "/permalink.php"):
            values = parse_qs(parsed.query, max_num_fields=30)
            post, page = values.get("story_fbid", []), values.get("id", [])
            if len(post) == len(page) == 1 and _PHOTO_ID.fullmatch(page[0]):
                if _PHOTO_ID.fullmatch(post[0]):
                    return ("story", page[0], post[0])
    except ValueError:
        return None
    return None


class FacebookPublisher:
    def __init__(
        self,
        account: FacebookAccount,
        vault: CredentialVault,
        sessions: async_sessionmaker[AsyncSession],
        image_storage: ImageStorage | None,
    ) -> None:
        self._account = account
        self._vault = vault
        self._sessions = sessions
        self._image_storage = image_storage

    def permits_target(self, request: FacebookRequest) -> bool:
        return request.destination_url == self._account.page_url and request.credential_ref == str(
            self._account.credential_id
        )

    def supports_content(self, request: FacebookRequest) -> bool:
        try:
            _text(request)
        except ValueError:
            return False
        return (
            not isinstance(request, AutomaticDeliveryRequest)
            or request.image is None
            or (
                self._image_storage is not None
                and request.image.media_type in IMAGE_MEDIA_TYPES.values()
                and 0 < request.image.size <= MAX_IMAGE_BYTES
            )
        )

    async def _token(self) -> SecretStr:
        async with self._sessions() as session:
            return await self._vault.resolve(
                session, self._account.credential_id, self._account.scope
            )

    async def _photo(self, image: DraftImageView) -> tuple[bytes, str]:
        if (
            image.media_type not in IMAGE_MEDIA_TYPES.values()
            or not 0 < image.size <= MAX_IMAGE_BYTES
        ):
            raise DeliveryRefused("invalid_post")
        if self._image_storage is None:
            raise DeliveryRefused("temporary_failure")
        async with self._sessions() as session:
            record = await session.get(DraftImage, image.id)
        if record is None or image_view(record) != image:
            raise DeliveryRefused("invalid_post")
        return await read_image(self._image_storage, record), image.media_type

    def _own_post_id(self, value: object) -> str | None:
        if (
            isinstance(value, str)
            and _POST_ID.fullmatch(value)
            and value.startswith(f"{self._account.page_id}_")
        ):
            return value
        return None

    async def publish(self, request: FacebookRequest) -> ControlObservation:
        if not self.permits_target(request):
            return _observation(request)
        try:
            text = _text(request)
        except ValueError:
            return _observation(request, "absent", rejection="invalid_post")
        image = request.image if isinstance(request, AutomaticDeliveryRequest) else None
        try:
            photo = await self._photo(image) if image is not None else None
            token = await self._token()
        except DeliveryRefused as error:
            return _observation(request, "absent", rejection=error.reason)
        except CredentialUnavailable:
            return _observation(request, "absent", rejection="credential_unavailable")
        except (ImageStorageUnavailable, OSError, SQLAlchemyError):
            return _observation(request, "absent", rejection="temporary_failure")
        suffix, field = ("photos", "caption") if photo is not None else ("feed", "message")
        try:
            payload = await facebook_graph(
                "POST",
                f"/{self._account.page_id}/{suffix}",
                token,
                data={field: text},
                photo=photo,
            )
        except FacebookGraphError as error:
            reason = _rejection(error)
            if reason is not None:
                return _observation(request, "absent", rejection=reason, retry_at=error.retry_at)
            return _observation(request, retry_at=error.retry_at)
        except ExternalRequestError as error:
            if error.code == "credential_unavailable":
                return _observation(request, "absent", rejection="credential_unavailable")
            if error.code == "invalid_publication_request":
                return _observation(request, "absent", rejection="invalid_post")
            return _observation(request)
        post_id = self._own_post_id(payload.get("post_id" if photo is not None else "id"))
        if post_id is None:
            return _observation(request)
        photo_id = None
        if photo is not None:
            received = payload.get("id")
            if not isinstance(received, str) or not _PHOTO_ID.fullmatch(received):
                return _observation(request)
            photo_id = received
        return _observation(request, "accepted", _reference(request, post_id, photo_id))

    async def lookup(
        self, request: FacebookRequest, provider_reference: str | None
    ) -> ControlObservation:
        if not self.permits_target(request):
            return _observation(request)
        receipt = facebook_publication_receipt(request.attempt_id, provider_reference)
        if receipt is None or self._own_post_id(receipt[0]) is None:
            return _observation(request)
        post_id, photo_id = receipt
        has_image = isinstance(request, AutomaticDeliveryRequest) and request.image is not None
        if has_image != (photo_id is not None):
            return _observation(request)
        return await self._verify(request, post_id, photo_id)

    async def verify_publication_url(
        self, request: AutomaticDeliveryRequest, publication_url: str, *, reserved_at: datetime
    ) -> ControlObservation:
        # Ссылка не позволяет сверить файл, если Meta не вернула ID отправленного фото.
        if (
            not self.permits_target(request)
            or request.image is not None
            or reserved_at.utcoffset() is None
            or (expected := _permalink_key(publication_url)) is None
        ):
            return _observation(request)
        since = reserved_at.replace(microsecond=0)
        until = reserved_at + _URL_EVIDENCE_WINDOW
        try:
            payload = await facebook_graph(
                "GET",
                f"/{self._account.page_id}/feed",
                await self._token(),
                params={
                    "fields": "id,permalink_url",
                    "since": str(int(since.timestamp())),
                    "until": str(int(until.timestamp()) + 1),
                    "limit": "50",
                },
            )
        except FacebookGraphError as error:
            return _observation(request, retry_at=error.retry_at)
        except (CredentialUnavailable, ExternalRequestError, SQLAlchemyError):
            return _observation(request)
        posts = payload.get("data")
        if not isinstance(posts, list):
            return _observation(request)
        ids = {
            post_id
            for post in posts
            if isinstance(post, dict)
            and _permalink_key(post.get("permalink_url")) == expected
            and (post_id := self._own_post_id(post.get("id"))) is not None
        }
        if len(ids) != 1:
            return _observation(request)
        return await self._verify(request, ids.pop(), None, period=(since, until))

    async def _verify(
        self,
        request: FacebookRequest,
        post_id: str,
        photo_id: str | None,
        *,
        period: tuple[datetime, datetime] | None = None,
    ) -> ControlObservation:
        reference = _reference(request, post_id, photo_id)
        unknown = _observation(request, reference=reference if period is None else None)
        try:
            expected = _text(request)
            token = await self._token()
            post = await facebook_graph(
                "GET", f"/{post_id}", token, params={"fields": _POST_FIELDS}
            )
            published_at = _already_published(post, post_id, self._account.page_id)
            if (
                published_at is None
                or (period is not None and not period[0] <= published_at <= period[1])
                or not _attachment_matches(post, photo_id)
            ):
                return unknown
            message = post.get("message")
            if photo_id is not None and message in (None, ""):
                photo = await facebook_graph(
                    "GET", f"/{photo_id}", token, params={"fields": "id,from{id},name"}
                )
                author = photo.get("from")
                if (
                    photo.get("id") != photo_id
                    or not isinstance(author, dict)
                    or author.get("id") != self._account.page_id
                ):
                    return unknown
                message = photo.get("name")
            if not _same_text(message, expected):
                return unknown
        except FacebookGraphError as error:
            return _observation(
                request, reference=unknown.provider_reference, retry_at=error.retry_at
            )
        except (CredentialUnavailable, ExternalRequestError, SQLAlchemyError, ValueError):
            return unknown
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="published",
            provider_reference=reference,
            provider_post_id=post_id,
            published_at=published_at.astimezone(UTC),
        )
