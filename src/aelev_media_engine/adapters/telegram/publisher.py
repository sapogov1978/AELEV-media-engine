"""Выпуск и независимая сверка поста в публичном канале Telegram."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from uuid import UUID

from PIL import Image
from pydantic import SecretStr
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.telegram.address import canonical_telegram_channel_url
from aelev_media_engine.adapters.telegram.bot_api import (
    TELEGRAM_BOT_ORIGIN,
    TelegramMethod,
    call_telegram_bot,
)
from aelev_media_engine.adapters.telegram.formatting import (
    RenderedTelegramPost,
    render_telegram_post,
)
from aelev_media_engine.adapters.telegram.post import read_telegram_post
from aelev_media_engine.adapters.telegram.transport import TelegramPhoto, request_telegram_bot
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
from aelev_media_engine.security.credentials import (
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.security.egress import CredentialReference, ExternalRequestError

TELEGRAM_ADAPTER_KEY = "telegram"
_PUBLIC_POST_URL = re.compile(r"https://t\.me/([A-Za-z][A-Za-z0-9_]{3,31})/([1-9][0-9]{0,9})")
_RECEIPT = re.compile(r"([1-9][0-9]{0,9}):([1-9][0-9]{0,11})")
_MAX_DATE = 253_402_300_799
type TelegramRequest = ControlDeliveryRequest | AutomaticDeliveryRequest


def telegram_public_channel_username(url: str) -> str:
    canonical = canonical_telegram_channel_url(url)
    if canonical is None:
        raise ValueError("Укажите адрес публичного Telegram-канала в формате https://t.me/имя")
    return canonical.rsplit("/", 1)[1]


def telegram_publication_receipt(
    attempt_id: UUID, provider_reference: str | None
) -> tuple[int, datetime] | None:
    prefix = f"telegram:v1:{attempt_id}:"
    if provider_reference is None or not provider_reference.startswith(prefix):
        return None
    receipt = _RECEIPT.fullmatch(provider_reference.removeprefix(prefix))
    if receipt is None:
        return None
    date = int(receipt[2])
    message_id = _message_id(int(receipt[1]))
    if message_id is None or not 0 < date <= _MAX_DATE:
        return None
    return message_id, datetime.fromtimestamp(date, UTC)


def _chat_id(value: object) -> int | None:
    if type(value) is int and -(2**52) < value < 0:
        return value
    return None


def _channel(value: object, username: str) -> int | None:
    if not isinstance(value, dict) or value.get("type") != "channel":
        return None
    canonical = value.get("username")
    if not isinstance(canonical, str) or canonical.lower() != username:
        return None
    return _chat_id(value.get("id"))


@dataclass(frozen=True, slots=True)
class TelegramAccount:
    credential_id: UUID
    channel_url: str
    chat_id: int

    def __post_init__(self) -> None:
        if canonical_telegram_channel_url(self.channel_url) != self.channel_url:
            raise ValueError("Укажите канонический адрес Telegram-канала из реестра")
        if not isinstance(self.credential_id, UUID) or _chat_id(self.chat_id) is None:
            raise ValueError("Некорректная привязка Telegram-канала")

    @property
    def username(self) -> str:
        return telegram_public_channel_username(self.channel_url)

    @property
    def scope(self) -> CredentialScope:
        identity = f"{self.username}/{self.chat_id}".encode()
        return CredentialScope(
            TELEGRAM_ADAPTER_KEY, f"v1:{sha256(identity).hexdigest()}", "publish"
        )


async def discover_telegram_channel(url: str, token: SecretStr) -> int:
    username = telegram_public_channel_username(url)
    scope = CredentialScope(TELEGRAM_ADAPTER_KEY, f"setup:{username}", "publish")
    chat = await call_telegram_bot(
        "getChat", {"chat_id": f"@{username}"}, scope=scope, setup_token=token
    )
    chat_id = _channel(chat, username)
    if chat_id is None:
        raise ValueError("Бот не видит этот публичный Telegram-канал")
    bot = await call_telegram_bot("getMe", {}, scope=scope, setup_token=token)
    if bot is None or bot.get("is_bot") is not True:
        raise ValueError("Telegram не подтвердил токен бота")
    bot_id = bot.get("id")
    if type(bot_id) is not int or not 0 < bot_id < 2**52:
        raise ValueError("Telegram не подтвердил ID бота")
    member = await call_telegram_bot(
        "getChatMember", {"chat_id": chat_id, "user_id": bot_id}, scope=scope, setup_token=token
    )
    if (
        member is None
        or member.get("status") != "administrator"
        or member.get("can_post_messages") is not True
    ):
        raise ValueError("Добавьте бота администратором канала с правом публиковать сообщения")
    return chat_id


def _publication_post(request: TelegramRequest) -> RenderedTelegramPost | None:
    if isinstance(request, AutomaticDeliveryRequest):
        if request.source_attribution == "forward":
            return None
        return render_telegram_post(
            title=request.title,
            text=request.text,
            source_url=request.source_url,
            editorial_tag=request.editorial_tag,
            tags=request.tags,
            has_photo=request.image is not None,
        )
    return render_telegram_post(title=request.title, text=request.text)


def _message_id(value: object) -> int | None:
    if type(value) is int and 0 < value < 2**31:
        return value
    return None


def _reference(request: TelegramRequest, message_id: int, date: int) -> str:
    return f"telegram:v1:{request.attempt_id}:{message_id}:{date}"


def _accepted(request: TelegramRequest, message_id: int, date: int) -> ControlObservation:
    return ControlObservation(
        attempt_id=request.attempt_id,
        destination_url=request.destination_url,
        state="accepted",
        provider_reference=_reference(request, message_id, date),
    )


def _unknown(request: TelegramRequest) -> ControlObservation:
    return ControlObservation(
        attempt_id=request.attempt_id, destination_url=request.destination_url, state="unknown"
    )


def _refused(
    request: TelegramRequest, reason: ControlRejection, retry_at: datetime | None = None
) -> ControlObservation:
    return ControlObservation(
        attempt_id=request.attempt_id,
        destination_url=request.destination_url,
        state="absent",
        rejection=reason,
        retry_at=retry_at,
    )


class TelegramPublisher:
    def __init__(
        self,
        account: TelegramAccount,
        vault: CredentialVault,
        sessions: async_sessionmaker[AsyncSession],
        image_storage: ImageStorage | None = None,
    ) -> None:
        self._image_storage = image_storage
        self._account = account
        self._vault = vault
        self._sessions = sessions
        self._scope = account.scope

    def permits_target(self, request: TelegramRequest) -> bool:
        return (
            request.destination_url == self._account.channel_url
            and request.credential_ref == str(self._account.credential_id)
        )

    def supports_content(self, request: TelegramRequest) -> bool:
        return _publication_post(request) is not None and (
            not isinstance(request, AutomaticDeliveryRequest)
            or request.image is None
            or self._image_storage is not None
        )

    async def _call(
        self,
        credential: CredentialReference,
        method: TelegramMethod,
        parameters: Mapping[str, object],
        *,
        attempt_id: UUID | None = None,
        photo: TelegramPhoto | None = None,
        report_refusal: bool = False,
    ) -> dict[str, object] | None:
        return await call_telegram_bot(
            method,
            parameters,
            scope=self._scope,
            credential=credential,
            vault=self._vault,
            sessions=self._sessions,
            attempt_id=attempt_id,
            photo=photo,
            report_refusal=report_refusal,
        )

    async def _verified_credential(
        self, *, report_refusal: bool = False
    ) -> CredentialReference | None:
        try:
            async with self._sessions() as session:
                revision = await self._vault.revision(
                    session, self._account.credential_id, self._scope
                )
        except CredentialUnavailable:
            if report_refusal:
                raise DeliveryRefused("credential_unavailable") from None
            return None
        except SQLAlchemyError:
            return None
        credential = CredentialReference(
            self._account.credential_id, self._scope, TELEGRAM_BOT_ORIGIN, revision
        )
        chat = await self._call(
            credential, "getChat", {"chat_id": self._account.chat_id}, report_refusal=report_refusal
        )
        if _channel(chat, self._account.username) != self._account.chat_id:
            return None
        return credential

    async def read_subscribers(self) -> int | None:
        credential = await self._verified_credential()
        if credential is None:
            return None
        try:
            response = await request_telegram_bot(
                "getChatMemberCount",
                json.dumps({"chat_id": self._account.chat_id}).encode(),
                scope=self._scope,
                credential_ref=credential,
                vault=self._vault,
                credential_sessions=self._sessions,
            )
            result = json.loads(response.body) if response.status_code == 200 else None
        except (ExternalRequestError, SQLAlchemyError, ValueError, RecursionError):
            return None
        if not isinstance(result, dict) or result.get("ok") is not True:
            return None
        count = result.get("result")
        return count if type(count) is int and 0 <= count < 2**63 else None

    async def _read_photo(self, image: DraftImageView) -> TelegramPhoto:
        if (
            image.media_type not in IMAGE_MEDIA_TYPES.values()
            or not 0 < image.size <= MAX_IMAGE_BYTES
        ):
            raise DeliveryRefused("invalid_post")
        if self._image_storage is None:
            raise DeliveryRefused("temporary_failure")
        try:
            async with self._sessions() as session:
                attachment = await session.get(DraftImage, image.id)
            if attachment is None or image_view(attachment) != image:
                raise DeliveryRefused("invalid_post")
            content = await read_image(self._image_storage, attachment)
        except (SQLAlchemyError, ImageStorageUnavailable, OSError) as error:
            raise DeliveryRefused("temporary_failure") from error
        try:
            with Image.open(BytesIO(content), formats=list(IMAGE_MEDIA_TYPES)) as photo:
                if IMAGE_MEDIA_TYPES.get(photo.format or "") != image.media_type:
                    raise DeliveryRefused("invalid_post")
                width, height = photo.size
        except (OSError, Image.DecompressionBombError) as error:
            raise DeliveryRefused("invalid_post") from error
        if width + height > 10_000 or max(width, height) > 20 * min(width, height):
            raise DeliveryRefused("invalid_post")
        return TelegramPhoto(image.media_type, content)

    async def publish(self, request: TelegramRequest) -> ControlObservation:
        post = _publication_post(request)
        if post is None or not self.permits_target(request):
            return _unknown(request)
        try:
            credential = await self._verified_credential(report_refusal=True)
        except DeliveryRefused as error:
            reason = "credential_unavailable" if error.reason == "invalid_post" else error.reason
            return _refused(request, reason, error.retry_at)
        if credential is None:
            return _refused(request, "temporary_failure")
        image = request.image if isinstance(request, AutomaticDeliveryRequest) else None
        try:
            photo = await self._read_photo(image) if image is not None else None
            result = await self._call(
                credential,
                post.method,
                {"chat_id": self._account.chat_id, **post.parameters()},
                attempt_id=request.attempt_id,
                photo=photo,
                report_refusal=True,
            )
        except DeliveryRefused as error:
            return _refused(request, error.reason, error.retry_at)
        if (
            result is None
            or not post.matches(result)
            or _channel(result.get("chat"), self._account.username) != self._account.chat_id
        ):
            return _unknown(request)
        if image is not None:
            variants = result.get("photo")
            if not isinstance(variants, list) or not any(
                isinstance(variant, dict)
                and isinstance(variant.get("file_unique_id"), str)
                and variant["file_unique_id"]
                for variant in variants
            ):
                return _unknown(request)
        message_id, date = _message_id(result.get("message_id")), result.get("date")
        if message_id is None or type(date) is not int or not 0 < date <= _MAX_DATE:
            return _unknown(request)
        return _accepted(request, message_id, date)

    async def lookup(
        self, request: TelegramRequest, provider_reference: str | None
    ) -> ControlObservation:
        receipt = telegram_publication_receipt(request.attempt_id, provider_reference)
        if receipt is None:
            return _unknown(request)
        message_id, instant = receipt
        return await self._verify(request, message_id, from_time=instant, to_time=instant)

    async def verify_publication_url(
        self, request: AutomaticDeliveryRequest, publication_url: str, *, reserved_at: datetime
    ) -> ControlObservation:
        if request.image is not None:
            # Публичная ссылка без квитанции Bot API не подтверждает согласованный файл.
            return _unknown(request)
        match = _PUBLIC_POST_URL.fullmatch(publication_url)
        if (
            match is None
            or match[1].lower() != self._account.username
            or reserved_at.utcoffset() is None
        ):
            return _unknown(request)
        message_id = _message_id(int(match[2]))
        if message_id is None:
            return _unknown(request)
        return await self._verify(
            request,
            message_id,
            from_time=reserved_at.replace(microsecond=0),
            to_time=reserved_at + timedelta(seconds=60),
        )

    async def _verify(
        self, request: TelegramRequest, message_id: int, *, from_time: datetime, to_time: datetime
    ) -> ControlObservation:
        rendered = _publication_post(request)
        if rendered is None or not self.permits_target(request):
            return _unknown(request)
        if await self._verified_credential() is None:
            return _unknown(request)
        post = await read_telegram_post(self._account.username, message_id)
        if (
            post is None
            or post.text != rendered.text
            or (post.bold_title is not None and post.bold_title != request.title)
            or post.has_photo != rendered.has_photo
            or not from_time <= post.published_at <= to_time
        ):
            return _unknown(request)
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="published",
            provider_reference=_reference(request, message_id, int(post.published_at.timestamp())),
            provider_post_id=str(message_id),
            published_at=post.published_at,
        )
