import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.account_fields import PublishedTextFormat
from aelev_media_engine.adapters.viber.channel import (
    discover_viber_channel,
    viber_channel_scope,
)
from aelev_media_engine.adapters.viber.transport import (
    CAPTION_LIMIT,
    TEXT_LIMIT,
    VIBER_CHANNEL_ORIGIN,
    request_viber_post,
    request_viber_webhook,
)
from aelev_media_engine.editorial.image_api import DraftImageView, image_view
from aelev_media_engine.editorial.image_storage import (
    ImageStorage,
    ImageStorageUnavailable,
    TemporaryImageAccess,
)
from aelev_media_engine.editorial.images import read_image
from aelev_media_engine.editorial.models import DraftImage
from aelev_media_engine.publication.automatic_content import append_publication_tags
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import (
    ControlDeliveryRequest,
    ControlObservation,
    ControlRejection,
)
from aelev_media_engine.security.credentials import (
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.security.egress import (
    CredentialReference,
    ExternalRequestError,
    ExternalResponse,
)

VIBER_ADAPTER_KEY = "viber"
type ViberRequest = ControlDeliveryRequest | AutomaticDeliveryRequest
_INVITATION = re.compile(r"[A-Za-z0-9+/=]{8,512}")
_REJECTIONS: dict[int, ControlRejection] = {
    2: "authentication",
    3: "invalid_post",
    4: "invalid_post",
    7: "permission",
    8: "account_not_found",
    9: "permission",
    10: "webhook_not_set",
    12: "rate_limited",
}
_CHANNEL_ID = re.compile(r"pa:[0-9]{1,40}")


def _viber_reply(response: ExternalResponse) -> tuple[int, object]:
    reply = json.loads(response.body) if response.status_code == 200 else None
    if not isinstance(reply, dict) or type(status := reply.get("status")) is not int:
        raise ValueError("Viber вернул некорректный ответ")
    message_token = reply.get("message_token")
    if status != 0 and message_token is not None:
        raise ValueError("Viber вернул отказ вместе с идентификатором поста")
    return status, message_token


def viber_channel_url(value: str) -> str:
    if len(value) > 2048 or any(ord(char) < 33 or ord(char) == 127 for char in value):
        raise ValueError("Укажите HTTPS-ссылку на канал Viber")
    try:
        url = urlsplit(value)
    except ValueError:
        raise ValueError("Укажите HTTPS-ссылку на канал Viber") from None
    query = parse_qs(url.query, keep_blank_values=True)
    invitations = query.get("g2", [])
    if (
        url.scheme != "https"
        or url.netloc != "invite.viber.com"
        or url.path not in {"", "/"}
        or url.fragment
        or set(query) - {"g2", "lang"}
        or len(invitations) != 1
        or not _INVITATION.fullmatch(invitations[0])
    ):
        raise ValueError("Укажите ссылку-приглашение на канал Viber")
    return value


@dataclass(frozen=True, slots=True)
class ViberControlAccount:
    credential_id: UUID
    channel_url: str
    channel_id: str

    def __post_init__(self) -> None:
        viber_channel_url(self.channel_url)
        if not _CHANNEL_ID.fullmatch(self.channel_id):
            raise ValueError("Viber не подтвердил ID канала")

    @property
    def scope(self) -> CredentialScope:
        return viber_channel_scope(self.channel_id)


def _message(title: str | None, text: str) -> str:
    if not text.strip():
        raise ValueError("Введите текст поста для Viber")
    if title is not None:
        if "*" in title or "\n" in title or "\r" in title:
            raise ValueError("Укажите заголовок Viber в одной строке без звёздочек")
        text = f"*{title}*\n\n{text}"
    return text


def viber_control_text(title: str | None, text: str) -> str:
    text = _message(title, text)
    if len(text) > TEXT_LIMIT.maximum:
        raise ValueError(
            f"Контрольный пост Viber должен содержать от 1 до {TEXT_LIMIT.maximum} символов"
        )
    return text


def preview_format(request: AutomaticDeliveryRequest) -> PublishedTextFormat:
    if request.source_attribution == "forward":
        raise ValueError("Для поста Viber укажите ссылку на источник")
    parts = (_message(request.title, request.text), request.source_url, request.editorial_tag)
    text = append_publication_tags("\n\n".join(part for part in parts if part), request.tags)
    limit = TEXT_LIMIT
    if request.image is not None:
        if request.image.media_type != "image/jpeg" or not 0 < request.image.size <= 1_000_000:
            raise ValueError("Для Viber выберите фото JPEG размером до 1 МБ")
        limit = CAPTION_LIMIT
    return PublishedTextFormat(text, len(text), limit.maximum, limit.unit)


class ViberPublisher:
    # Channels Post API не предоставляет операцию чтения опубликованного поста.
    editor_confirms_delivery = True

    def __init__(
        self,
        accounts: Iterable[ViberControlAccount],
        vault: CredentialVault,
        sessions: async_sessionmaker[AsyncSession],
        image_storage: ImageStorage | None,
    ) -> None:
        configured = list(accounts)
        self._accounts = {str(account.credential_id): account for account in configured}
        if len(configured) != len(self._accounts):
            raise ValueError("Обнаружены повторные привязки каналов Viber")
        self._vault = vault
        self._sessions = sessions
        self._storage = image_storage

    def permits_target(self, request: ViberRequest) -> bool:
        account = self._accounts.get(request.credential_ref)
        return account is not None and account.channel_url == request.destination_url

    def supports_content(self, request: AutomaticDeliveryRequest) -> bool:
        try:
            formatted = preview_format(request)
        except ValueError:
            return False
        return formatted.used <= formatted.maximum and (
            request.image is None or isinstance(self._storage, TemporaryImageAccess)
        )

    async def _photo_url(self, expected: DraftImageView) -> str:
        if not isinstance(self._storage, TemporaryImageAccess):
            raise ValueError("Хранилище не поддерживает временные ссылки")
        async with self._sessions() as session:
            image = await session.get(DraftImage, expected.id)
        if image is None or image_view(image) != expected:
            raise ValueError("Фото не соответствует согласованному посту")
        content = await read_image(self._storage, image)
        # Viber требует расширение .jpeg. Ключ оригинала заканчивается контрольной суммой.
        key = f"{image.object_key}.jpeg"
        await self._storage.put(key, content, image.media_type)
        return await self._storage.signed_read_url(key)

    async def read_subscribers(self, account: ViberControlAccount) -> int | None:
        try:
            async with self._sessions() as session:
                revision = await self._vault.revision(session, account.credential_id, account.scope)
                token = await self._vault.resolve(
                    session, account.credential_id, account.scope, expected_revision=revision
                )
            channel = await discover_viber_channel(token)
        except (CredentialUnavailable, SQLAlchemyError, ValueError):
            return None
        return channel.subscribers if channel.id == account.channel_id else None

    async def publish(self, request: ViberRequest) -> ControlObservation:
        outcome = ControlObservation(
            attempt_id=request.attempt_id, destination_url=request.destination_url, state="unknown"
        )
        if not self.permits_target(request):
            return outcome
        account = self._accounts[request.credential_ref]
        try:
            if isinstance(request, AutomaticDeliveryRequest):
                formatted = preview_format(request)
                if formatted.used > formatted.maximum:
                    raise ValueError("Пост превышает ограничение Viber")
                text = formatted.text
            else:
                text = viber_control_text(request.title, request.text)
        except ValueError:
            return outcome.model_copy(update={"state": "absent", "rejection": "invalid_post"})
        try:
            async with self._sessions() as session:
                revision = await self._vault.revision(session, account.credential_id, account.scope)
                token = await self._vault.resolve(
                    session, account.credential_id, account.scope, expected_revision=revision
                )
            channel = await discover_viber_channel(token)
            if channel.id != account.channel_id or len(channel.sender_ids) != 1:
                return outcome.model_copy(
                    update={"state": "absent", "rejection": "credential_unavailable"}
                )
        except CredentialUnavailable:
            return outcome.model_copy(
                update={"state": "absent", "rejection": "credential_unavailable"}
            )
        except (ExternalRequestError, SQLAlchemyError, ValueError):
            return outcome.model_copy(update={"state": "absent", "rejection": "temporary_failure"})
        media = None
        if isinstance(request, AutomaticDeliveryRequest) and request.image is not None:
            try:
                media = await self._photo_url(request.image)
            except ValueError:
                return outcome.model_copy(update={"state": "absent", "rejection": "invalid_post"})
            except (ImageStorageUnavailable, SQLAlchemyError):
                return outcome.model_copy(
                    update={"state": "absent", "rejection": "temporary_failure"}
                )
        reference = CredentialReference(
            account.credential_id, account.scope, VIBER_CHANNEL_ORIGIN, revision
        )

        async def post() -> tuple[int, object]:
            response = await request_viber_post(
                reference,
                vault=self._vault,
                credential_sessions=self._sessions,
                sender_id=channel.sender_ids[0],
                text=text,
                media=media,
            )
            return _viber_reply(response)

        try:
            status, message_token = await post()
            # Только webhookNotSet без квитанции подтверждает отсутствие поста и webhook.
            if status == 10:
                if not await self._connect_webhook(reference):
                    return outcome.model_copy(
                        update={"state": "absent", "rejection": "webhook_not_set"}
                    )
                status, message_token = await post()
        except (ExternalRequestError, CredentialUnavailable, SQLAlchemyError, ValueError):
            return outcome
        if reason := _REJECTIONS.get(status):
            return outcome.model_copy(update={"state": "absent", "rejection": reason})
        if status != 0:
            return outcome
        receipt = f"viber:v1:{request.attempt_id}"
        if type(message_token) is int and 0 < message_token < 2**64:
            receipt += f":{message_token}"
        return outcome.model_copy(update={"state": "accepted", "provider_reference": receipt})

    async def _connect_webhook(self, reference: CredentialReference) -> bool:
        try:
            response = await request_viber_webhook(
                reference, vault=self._vault, credential_sessions=self._sessions
            )
            status, _ = _viber_reply(response)
            return status == 0
        except (ExternalRequestError, CredentialUnavailable, SQLAlchemyError, ValueError):
            return False

    async def lookup(
        self, request: ViberRequest, provider_reference: str | None
    ) -> ControlObservation:
        prefix = f"viber:v1:{request.attempt_id}"
        accepted = (
            self.permits_target(request)
            and provider_reference is not None
            and (
                provider_reference == prefix
                or re.fullmatch(re.escape(prefix) + r":[1-9][0-9]{0,19}", provider_reference)
                is not None
            )
        )
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="accepted" if accepted else "unknown",
            provider_reference=provider_reference if accepted else None,
        )
