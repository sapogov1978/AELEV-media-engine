from collections.abc import Iterable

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
from aelev_media_engine.security.egress import ExternalRequestError

type WhatsAppRequest = AutomaticDeliveryRequest | ControlDeliveryRequest
_REFUSALS: dict[str, ControlRejection] = {
    "invalid_post": "invalid_post",
    "authentication": "authentication",
    "permission": "permission",
    "rate_limited": "rate_limited",
    "temporary_failure": "temporary_failure",
    "interface_unavailable": "temporary_failure",
    "invalid_session": "credential_unavailable",
    "invalid_channel": "invalid_post",
}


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


def _text(request: WhatsAppRequest) -> str:
    if isinstance(request, ControlDeliveryRequest):
        return validate_control(request.title, request.text)
    rendered = format_publication(request)
    if rendered.used > rendered.maximum:
        raise ValueError("Сократите текст для WhatsApp")
    return rendered.text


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

    async def _profile(self, account: WhatsAppAccount) -> SecretStr:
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
            profile = await self._profile(account)
        except ValueError:
            return _status(request, "absent", refusal=DeliveryRefused("invalid_post"))
        except DeliveryRefused as error:
            return _status(request, "absent", refusal=error)
        except CredentialUnavailable:
            return _status(request, "absent", refusal=DeliveryRefused("credential_unavailable"))
        except (ImageStorageUnavailable, SQLAlchemyError, OSError):
            return _status(request, "absent", refusal=DeliveryRefused("temporary_failure"))
        reference = f"whatsapp:web:{request.attempt_id}"
        try:
            response = await transport.send_post(
                profile,
                account.channel_id,
                account.destination_url,
                request.attempt_id,
                text,
                photo,
            )
        except ExternalRequestError as error:
            if error.code == "credential_unavailable":
                return _status(request, "absent", refusal=DeliveryRefused("credential_unavailable"))
            return _status(request, reference=reference)
        data = transport.as_object(response)
        reason = data.get("reason")
        if (
            response.status_code >= 400
            and data.get("status") == "absent"
            and isinstance(reason, str)
            and reason in _REFUSALS
        ):
            return _status(request, "absent", refusal=DeliveryRefused(_REFUSALS[reason]))
        if (
            response.status_code == 200
            and data.get("id") == str(request.attempt_id)
            and data.get("channel_id") == account.channel_id
            and data.get("status") == "published"
        ):
            return _status(request, "accepted", reference)
        return _status(request, reference=reference)

    async def lookup(
        self, request: WhatsAppRequest, provider_reference: str | None
    ) -> ControlObservation:
        reference = f"whatsapp:web:{request.attempt_id}"
        if not self.permits_target(request) or provider_reference not in (None, reference):
            return _status(request)
        account = self._accounts[request.credential_ref]
        try:
            profile = await self._profile(account)
            response = await transport.lookup_post(
                profile, account.channel_id, account.destination_url, request.attempt_id
            )
        except (CredentialUnavailable, ExternalRequestError, SQLAlchemyError, OSError):
            return _status(request, reference=reference)
        data = transport.as_object(response)
        post_id = data.get("message_id")
        if (
            response.status_code != 200
            or data.get("id") != str(request.attempt_id)
            or data.get("channel_id") != account.channel_id
            or data.get("status") != "published"
            or not isinstance(post_id, str)
            or not 0 < len(post_id) <= 128
        ):
            return _status(request, reference=reference)
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="published",
            provider_reference=reference,
            provider_post_id=post_id,
        )
