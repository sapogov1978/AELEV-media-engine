import json
import re
from base64 import b64encode
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.whatsapp import transport
from aelev_media_engine.adapters.whatsapp.account import WhatsAppAccount
from aelev_media_engine.adapters.whatsapp.formatting import format_publication, validate_control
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
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse

type WhatsAppRequest = AutomaticDeliveryRequest | ControlDeliveryRequest
_RECEIPT = re.compile(r"([A-Za-z0-9@_.-]{1,128})(?::(photo|sha256):([a-f0-9]{64}))?")
_REJECTIONS: dict[int, ControlRejection] = {
    400: "invalid_post",
    401: "authentication",
    402: "payment_required",
    403: "permission",
    413: "invalid_post",
    415: "invalid_post",
    429: "rate_limited",
}


def _receipt(reference: str | None, attempt_id: UUID, newsletter_id: str) -> re.Match[str] | None:
    prefix = f"whatsapp:v1:{attempt_id}:{newsletter_id}:"
    if reference is None or not reference.startswith(prefix):
        return None
    return _RECEIPT.fullmatch(reference[len(prefix) :])


def receipt_message_id(reference: str | None, attempt_id: UUID, newsletter_id: str) -> str | None:
    receipt = _receipt(reference, attempt_id, newsletter_id)
    return receipt[1] if receipt else None


def _status(
    request: WhatsAppRequest,
    state: ControlState = "unknown",
    reference: str | None = None,
    *,
    refusal: DeliveryRefused | None = None,
) -> ControlObservation:
    return ControlObservation(
        attempt_id=request.attempt_id,
        destination_url=request.destination_url,
        state=state,
        provider_reference=reference,
        rejection=refusal.reason if refusal else None,
        retry_at=refusal.retry_at if refusal else None,
    )


def _json(response: ExternalResponse) -> dict[str, object]:
    try:
        data = json.loads(response.body)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _confirmed_refusal(
    response: ExternalResponse, data: dict[str, object]
) -> DeliveryRefused | None:
    reason = _REJECTIONS.get(response.status_code)
    error = data.get("error")
    if (
        reason is None
        or not isinstance(error, dict)
        or type(error.get("code")) is not int
        or not isinstance(error.get("message"), str)
        or "message" in data
        or data.get("sent") is True
    ):
        return None
    seconds = response.headers.get("retry-after", "")
    retry_at = None
    if reason == "rate_limited" and re.fullmatch(r"[0-9]{1,9}", seconds):
        retry_at = datetime.now(UTC) + timedelta(seconds=int(seconds))
    return DeliveryRefused(reason, retry_at)


def _text(request: WhatsAppRequest) -> str:
    if isinstance(request, ControlDeliveryRequest):
        return validate_control(request.title, request.text)
    rendered = format_publication(request)
    if rendered.used > rendered.maximum:
        raise ValueError("Сократите текст для WhatsApp")
    return rendered.text


def _image_id(message: dict[str, object]) -> str | None:
    image = message.get("image")
    if isinstance(image, dict) and isinstance(media_id := image.get("id"), str) and media_id:
        return sha256(media_id.encode()).hexdigest()
    return None


def _matches(message: dict[str, object], text: str, receipt: re.Match[str]) -> bool:
    if receipt[2] is None:
        kind = message.get("type")
        if kind not in ("text", "link_preview"):
            return False
        item = message.get(str(kind))
        return isinstance(item, dict) and item.get("body") == text
    image = message.get("image")
    if (
        message.get("type") != "image"
        or not isinstance(image, dict)
        or image.get("caption") != text
    ):
        return False
    if receipt[2] == "photo":
        return _image_id(message) == receipt[3]
    return image.get("sha256") in (receipt[3], b64encode(bytes.fromhex(receipt[3])).decode())


class WhatsAppPublisher:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        accounts: Iterable[WhatsAppAccount],
        storage: ImageStorage | None = None,
        *,
        vault: CredentialVault | None = None,
    ) -> None:
        self._sessions = sessions
        self._accounts = {account.credential_ref: account for account in accounts}
        self._storage = storage
        self._vault = vault or CredentialVault.from_environment()

    def permits_target(self, request: WhatsAppRequest) -> bool:
        account = self._accounts.get(request.credential_ref)
        return account is not None and account.destination_url == request.destination_url

    def supports_content(self, request: WhatsAppRequest) -> bool:
        try:
            _text(request)
        except ValueError:
            return False
        image = request.image if isinstance(request, AutomaticDeliveryRequest) else None
        return image is None or (
            self._storage is not None
            and image.media_type in IMAGE_MEDIA_TYPES.values()
            and 0 < image.size <= MAX_IMAGE_BYTES
        )

    async def _token(self, account: WhatsAppAccount) -> SecretStr:
        async with self._sessions() as session:
            return await self._vault.resolve(session, account.credential_id, account.scope)

    async def _photo(self, image: DraftImageView) -> tuple[str, bytes]:
        if self._storage is None:
            raise DeliveryRefused("temporary_failure")
        if (
            image.media_type not in IMAGE_MEDIA_TYPES.values()
            or not 0 < image.size <= MAX_IMAGE_BYTES
        ):
            raise DeliveryRefused("invalid_post")
        async with self._sessions() as session:
            record = await session.get(DraftImage, image.id)
        if record is None or image_view(record) != image:
            raise DeliveryRefused("invalid_post")
        return image.media_type, await read_image(self._storage, record)

    async def publish(self, request: WhatsAppRequest) -> ControlObservation:
        if not self.permits_target(request):
            return _status(request)
        account = self._accounts[request.credential_ref]
        image = request.image if isinstance(request, AutomaticDeliveryRequest) else None
        try:
            text = _text(request)
            photo = await self._photo(image) if image else None
            token = await self._token(account)
        except ValueError:
            return _status(request, "absent", refusal=DeliveryRefused("invalid_post"))
        except DeliveryRefused as error:
            return _status(request, "absent", refusal=error)
        except CredentialUnavailable:
            return _status(request, "absent", refusal=DeliveryRefused("credential_unavailable"))
        except (ImageStorageUnavailable, SQLAlchemyError, OSError):
            return _status(request, "absent", refusal=DeliveryRefused("temporary_failure"))
        try:
            response = await transport.send_newsletter_post(
                token, account.newsletter_id, text, photo
            )
        except ExternalRequestError as error:
            if error.code == "credential_unavailable":
                return _status(request, "absent", refusal=DeliveryRefused("credential_unavailable"))
            return _status(request)
        except (OSError, TimeoutError):
            return _status(request)
        data = _json(response)
        if refusal := _confirmed_refusal(response, data):
            return _status(request, "absent", refusal=refusal)
        message = data.get("message")
        if (
            response.status_code != 200
            or data.get("sent") is not True
            or not isinstance(message, dict)
            or message.get("chat_id") != account.newsletter_id
            or message.get("from_me") is not True
        ):
            return _status(request)
        message_id = message.get("id")
        if not isinstance(message_id, str) or not re.fullmatch(
            r"[A-Za-z0-9@_.-]{1,128}", message_id
        ):
            return _status(request)
        reference = f"whatsapp:v1:{request.attempt_id}:{account.newsletter_id}:{message_id}"
        if image:
            media_id = _image_id(message)
            reference += f":photo:{media_id}" if media_id else f":sha256:{image.sha256}"
        return _status(request, "accepted", reference)

    async def lookup(
        self, request: WhatsAppRequest, provider_reference: str | None
    ) -> ControlObservation:
        if not self.permits_target(request):
            return _status(request)
        account = self._accounts[request.credential_ref]
        receipt = _receipt(provider_reference, request.attempt_id, account.newsletter_id)
        if not receipt or (receipt[2] is not None) != (
            isinstance(request, AutomaticDeliveryRequest) and request.image is not None
        ):
            return _status(request)
        try:
            token = await self._token(account)
            message = await transport.find_newsletter_message(
                token, account.newsletter_id, receipt[1]
            )
            if message is None or not _matches(message, _text(request), receipt):
                return _status(request, reference=provider_reference)
            timestamp = message.get("timestamp")
            if (
                isinstance(timestamp, bool)
                or not isinstance(timestamp, (int, float))
                or timestamp <= 0
            ):
                return _status(request, reference=provider_reference)
            when = datetime.fromtimestamp(timestamp, UTC)
            status = message.get("status")
            if status == "failed":
                return _status(request, "absent", reference=provider_reference)
            if status not in ("sent", "delivered", "read"):
                return _status(request, reference=provider_reference)
        except (
            CredentialUnavailable,
            ExternalRequestError,
            SQLAlchemyError,
            OSError,
            ValueError,
            OverflowError,
        ):
            return _status(request, reference=provider_reference)
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="published",
            provider_reference=provider_reference,
            provider_post_id=receipt[1],
            published_at=when,
        )
