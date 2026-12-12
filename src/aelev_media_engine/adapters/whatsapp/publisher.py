import re
from datetime import datetime
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.whatsapp.account import WhatsAppAccount, channel_update
from aelev_media_engine.adapters.whatsapp.device import run_device
from aelev_media_engine.adapters.whatsapp.formatting import render_publication, validate_control
from aelev_media_engine.adapters.whatsapp.transport import (
    RunRequest,
    RunResult,
    WhatsAppClientError,
)
from aelev_media_engine.editorial.image_api import DraftImageView, image_view
from aelev_media_engine.editorial.image_storage import ImageStorage, ImageStorageUnavailable
from aelev_media_engine.editorial.images import IMAGE_MEDIA_TYPES, MAX_IMAGE_BYTES, read_image
from aelev_media_engine.editorial.models import DraftImage
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import (
    ControlDeliveryRequest,
    ControlObservation,
    ControlRejection,
    DeliveryRefused,
)
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault

type DeliveryRequest = ControlDeliveryRequest | AutomaticDeliveryRequest

_RECEIPT = re.compile(r"[A-Fa-f0-9]{22}:([1-9][0-9]{0,19})")
_REFUSALS: dict[str, ControlRejection] = {
    "invalid_request": "invalid_post",
    "invalid_session": "credential_unavailable",
    "session_unavailable": "credential_unavailable",
    "not_channel_admin": "permission",
    "channel_mismatch": "permission",
    "channel_unavailable": "temporary_failure",
    "connect_failed": "temporary_failure",
    "media_failed": "temporary_failure",
    "client_busy": "temporary_failure",
    "client_unavailable": "temporary_failure",
    "rate_limited": "rate_limited",
}


def _text(request: DeliveryRequest) -> str:
    if isinstance(request, AutomaticDeliveryRequest):
        return render_publication(request)
    return validate_control(request.title, request.text)


def _reference_prefix(request: DeliveryRequest) -> str:
    return f"whatsapp:v1:{request.attempt_id}:"


def _photo_supported(image: DraftImageView) -> bool:
    return image.media_type in IMAGE_MEDIA_TYPES.values() and 0 < image.size <= MAX_IMAGE_BYTES


class WhatsAppPublisher:
    def __init__(
        self,
        account: WhatsAppAccount,
        vault: CredentialVault,
        sessions: async_sessionmaker[AsyncSession],
        image_storage: ImageStorage | None,
    ) -> None:
        self._account = account
        self._vault = vault
        self._sessions = sessions
        self._image_storage = image_storage

    def permits_target(self, request: DeliveryRequest) -> bool:
        return (
            request.destination_url == self._account.channel_url
            and request.credential_ref == str(self._account.credential_id)
        )

    def supports_content(self, request: DeliveryRequest) -> bool:
        try:
            _text(request)
        except ValueError:
            return False
        return (
            not isinstance(request, AutomaticDeliveryRequest)
            or request.image is None
            or (self._image_storage is not None and _photo_supported(request.image))
        )

    async def _commands(self, payload: RunRequest) -> RunResult:
        async with self._sessions() as session:
            credential = await self._vault.resolve(
                session, self._account.credential_id, self._account.scope
            )
        try:
            device_ref = UUID(credential.get_secret_value())
        except ValueError:
            raise CredentialUnavailable() from None
        return await run_device(self._sessions, self._vault, device_ref, payload)

    async def _photo(self, image: DraftImageView) -> bytes:
        if not _photo_supported(image):
            raise DeliveryRefused("invalid_post")
        if self._image_storage is None:
            raise DeliveryRefused("temporary_failure")
        async with self._sessions() as session:
            record = await session.get(DraftImage, image.id)
        if record is None or image_view(record) != image:
            raise DeliveryRefused("invalid_post")
        return await read_image(self._image_storage, record)

    async def _payload(
        self,
        request: DeliveryRequest,
        *,
        lookup: bool = False,
        reference: str | None = None,
        post_id: str | None = None,
    ) -> RunRequest:
        text = _text(request)
        image = request.image if isinstance(request, AutomaticDeliveryRequest) else None
        return RunRequest(
            operation="lookup" if lookup else "publish",
            code=self._account.code,
            channel_id=self._account.channel_id,
            attempt_id=request.attempt_id,
            text=text,
            photo=None if image is None else await self._photo(image),
            media_type=None if image is None else image.media_type,
            reference=reference,
            post_id=post_id,
        )

    async def publish(self, request: DeliveryRequest) -> ControlObservation:
        unknown = ControlObservation(
            attempt_id=request.attempt_id, destination_url=request.destination_url, state="unknown"
        )
        if not self.permits_target(request):
            return unknown
        try:
            payload = await self._payload(request)
        except ValueError:
            return _refused(unknown, "invalid_post")
        except DeliveryRefused as error:
            return _refused(unknown, error.reason)
        except (ImageStorageUnavailable, OSError, SQLAlchemyError):
            return _refused(unknown, "temporary_failure")
        try:
            result = await self._commands(payload)
        except CredentialUnavailable:
            return _refused(unknown, "credential_unavailable")
        except WhatsAppClientError as error:
            return _refused(unknown, _REFUSALS.get(error.reason))
        except (OSError, SQLAlchemyError):
            return unknown
        if result.state == "refused":
            return _refused(unknown, _REFUSALS.get(result.reason or ""))
        reference = result.reference
        if result.state != "accepted" or reference is None or not _RECEIPT.fullmatch(reference):
            return unknown
        return unknown.model_copy(
            update={
                "state": "accepted",
                "provider_reference": _reference_prefix(request) + reference,
            }
        )

    async def lookup(
        self, request: DeliveryRequest, provider_reference: str | None
    ) -> ControlObservation:
        return await self._lookup(request, provider_reference)

    async def _lookup(
        self,
        request: DeliveryRequest,
        provider_reference: str | None,
        *,
        post_id: str | None = None,
    ) -> ControlObservation:
        prefix = _reference_prefix(request)
        unknown = ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="unknown",
            provider_reference=provider_reference,
        )
        if not self.permits_target(request):
            return unknown
        reference = None
        if provider_reference is not None:
            if not provider_reference.startswith(prefix):
                return unknown
            reference = provider_reference.removeprefix(prefix)
            if not _RECEIPT.fullmatch(reference):
                return unknown
        try:
            result = await self._commands(
                await self._payload(request, lookup=True, reference=reference, post_id=post_id)
            )
        except (
            CredentialUnavailable,
            DeliveryRefused,
            ImageStorageUnavailable,
            OSError,
            SQLAlchemyError,
            ValueError,
            WhatsAppClientError,
        ):
            return unknown
        receipt = _RECEIPT.fullmatch(result.reference or "")
        if (
            result.state != "published"
            or receipt is None
            or receipt[1] != result.post_id
            or result.published_at is None
            or (reference is not None and reference != result.reference)
        ):
            return unknown
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="published",
            provider_reference=prefix + receipt[0],
            provider_post_id=receipt[1],
            published_at=result.published_at,
        )

    async def verify_publication_url(
        self, request: AutomaticDeliveryRequest, publication_url: str, *, reserved_at: datetime
    ) -> ControlObservation:
        unknown = ControlObservation(
            attempt_id=request.attempt_id, destination_url=request.destination_url, state="unknown"
        )
        update = channel_update(publication_url)
        if update is None or update[0] != self._account.code:
            return unknown
        verified = await self._lookup(request, None, post_id=update[1])
        if verified.provider_post_id == update[1]:
            return verified
        return unknown

    async def subscribers(self) -> int | None:
        try:
            result = await self._commands(
                RunRequest("inspect", self._account.code, channel_id=self._account.channel_id)
            )
        except (CredentialUnavailable, OSError, SQLAlchemyError, WhatsAppClientError):
            return None
        return result.subscriber_count if result.state == "ready" else None


def _refused(result: ControlObservation, reason: ControlRejection | None) -> ControlObservation:
    if reason is None:
        return result
    return result.model_copy(update={"state": "absent", "rejection": reason})
