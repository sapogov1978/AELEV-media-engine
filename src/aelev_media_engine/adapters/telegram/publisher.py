"""Выпуск и независимая сверка поста в публичном канале Telegram."""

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
from aelev_media_engine.adapters.telegram.post import read_telegram_post
from aelev_media_engine.adapters.telegram.transport import TelegramPhoto
from aelev_media_engine.editorial.image_api import DraftImageView, image_view
from aelev_media_engine.editorial.image_storage import ImageStorage, ImageStorageUnavailable
from aelev_media_engine.editorial.images import read_image
from aelev_media_engine.editorial.models import DraftImage
from aelev_media_engine.publication.automatic_content import append_publication_tags
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import (
    ControlDeliveryRequest,
    ControlObservation,
)
from aelev_media_engine.security.credentials import (
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.security.egress import CredentialReference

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


def _publication_text(request: TelegramRequest) -> str | None:
    if not request.text.strip():
        return None
    parts = [value for value in (request.title, request.text) if value is not None]
    limit = 4096
    tags: tuple[str, ...] = ()
    if isinstance(request, AutomaticDeliveryRequest):
        tags = request.tags
        if request.source_attribution == "forward":
            return None
        if request.image is not None:
            limit = 1024
        if request.source_url is not None:
            parts.append(request.source_url)
        if request.editorial_tag is not None:
            parts.append(request.editorial_tag)
    text = append_publication_tags("\n\n".join(parts), tags)
    if any(char in text for char in ("\r", "\x00")) or text != text.strip():
        return None
    try:
        size = len(text.encode("utf-16-le"))
    except UnicodeEncodeError:
        return None
    if size > 2 * limit:
        return None
    return text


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
        return _publication_text(request) is not None and (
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
        )

    async def _verified_credential(self) -> CredentialReference | None:
        try:
            async with self._sessions() as session:
                revision = await self._vault.revision(
                    session, self._account.credential_id, self._scope
                )
        except (CredentialUnavailable, SQLAlchemyError):
            return None
        credential = CredentialReference(
            self._account.credential_id, self._scope, TELEGRAM_BOT_ORIGIN, revision
        )
        chat = await self._call(credential, "getChat", {"chat_id": self._account.chat_id})
        if _channel(chat, self._account.username) != self._account.chat_id:
            return None
        return credential

    async def _read_photo(self, image: DraftImageView) -> TelegramPhoto | None:
        if self._image_storage is None:
            return None
        try:
            async with self._sessions() as session:
                attachment = await session.get(DraftImage, image.id)
            if attachment is None or image_view(attachment) != image:
                return None
            content = await read_image(self._image_storage, attachment)
            with Image.open(BytesIO(content), formats=("PNG", "JPEG")) as photo:
                width, height = photo.size
        except (SQLAlchemyError, ImageStorageUnavailable, OSError, Image.DecompressionBombError):
            return None
        if width + height > 10_000 or max(width, height) > 20 * min(width, height):
            return None
        return TelegramPhoto(image.media_type, content)

    async def publish(self, request: TelegramRequest) -> ControlObservation:
        text = _publication_text(request)
        if text is None or not self.permits_target(request):
            return _unknown(request)
        credential = await self._verified_credential()
        if credential is None:
            return _unknown(request)
        image = request.image if isinstance(request, AutomaticDeliveryRequest) else None
        content_key = "text" if image is None else "caption"
        entities_key = "entities" if image is None else "caption_entities"
        parameters: dict[str, object] = {"chat_id": self._account.chat_id, content_key: text}
        bold = None
        if request.title:
            bold = {
                "type": "bold",
                "offset": 0,
                "length": len(request.title.encode("utf-16-le")) // 2,
            }
            parameters[entities_key] = [bold]
        if image is None:
            parameters["link_preview_options"] = {"is_disabled": True}
            result = await self._call(
                credential, "sendMessage", parameters, attempt_id=request.attempt_id
            )
        else:
            photo = await self._read_photo(image)
            if photo is None:
                return _unknown(request)
            result = await self._call(
                credential,
                "sendPhoto",
                parameters,
                attempt_id=request.attempt_id,
                photo=photo,
            )
        if (
            result is None
            or result.get(content_key) != text
            or _channel(result.get("chat"), self._account.username) != self._account.chat_id
        ):
            return _unknown(request)
        entities = result.get(entities_key)
        if bold is not None and (not isinstance(entities, list) or bold not in entities):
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
        prefix = f"telegram:v1:{request.attempt_id}:"
        if provider_reference is None or not provider_reference.startswith(prefix):
            return _unknown(request)
        receipt = _RECEIPT.fullmatch(provider_reference.removeprefix(prefix))
        if receipt is None:
            return _unknown(request)
        date = int(receipt[2])
        message_id = _message_id(int(receipt[1]))
        if message_id is None or not 0 < date <= _MAX_DATE:
            return _unknown(request)
        instant = datetime.fromtimestamp(date, UTC)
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
        text = _publication_text(request)
        if text is None or not self.permits_target(request):
            return _unknown(request)
        if await self._verified_credential() is None:
            return _unknown(request)
        post = await read_telegram_post(self._account.username, message_id)
        expects_photo = isinstance(request, AutomaticDeliveryRequest) and request.image is not None
        if (
            post is None
            or post.text != text
            or (post.bold_title is not None and post.bold_title != request.title)
            or post.has_photo != expects_photo
            or not from_time <= post.published_at <= to_time
        ):
            return _unknown(request)
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="published",
            provider_reference=_reference(request, message_id, int(post.published_at.timestamp())),
            provider_post_id=str(message_id),
        )
