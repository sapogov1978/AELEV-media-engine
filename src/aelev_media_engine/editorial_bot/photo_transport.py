import asyncio
import json
import re
from collections.abc import Mapping
from typing import Literal
from uuid import uuid4

import httpcore
from pydantic import JsonValue, SecretStr

from aelev_media_engine.adapters.telegram.formatting import RenderedTelegramPost
from aelev_media_engine.adapters.telegram.transport import TelegramPhoto
from aelev_media_engine.editorial.images import (
    IMAGE_MEDIA_TYPES,
    MAX_IMAGE_BYTES,
    InvalidDraftImage,
    validate_image,
)
from aelev_media_engine.security import egress
from aelev_media_engine.security.access import MAX_TELEGRAM_USER_ID

_ORIGIN = "https://api.telegram.org"
_TOKEN = re.compile(r"[1-9][0-9]{0,18}:[A-Za-z0-9_-]{20,128}")
_FILE_PATH = re.compile(r"[\w-]+(?:\.[\w-]+)*(?:/[\w-]+(?:\.[\w-]+)*)*", re.ASCII)
_JSON = frozenset({"application/json"})
_PHOTO = frozenset((*IMAGE_MEDIA_TYPES.values(), "application/octet-stream"))
_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png"}
_EDIT_FIELDS = ("text", "parse_mode", "entities", "link_preview_options", "reply_markup")


class EditorialBotTransportError(RuntimeError):
    pass


async def _exchange(
    token: SecretStr,
    *,
    method: Literal["GET", "POST"],
    path: str,
    content: bytes | None = None,
    content_type: str = "application/json",
) -> egress.ExternalResponse:
    secret = token.get_secret_value()
    if not _TOKEN.fullmatch(secret) or secret in path or (content and secret.encode() in content):
        raise EditorialBotTransportError("Некорректный запрос к боту редакции")

    reading_photo = method == "GET"
    types = _PHOTO if reading_photo else _JSON
    limit = MAX_IMAGE_BYTES if reading_photo else 131_072
    timeout = 12.0 if reading_photo or content_type != "application/json" else 5.0
    log_context = egress._EXTERNAL_REQUEST.set(True)
    try:
        async with asyncio.timeout(timeout):
            endpoint = egress._parse_endpoint(_ORIGIN + path)
            addresses = await egress._addresses(endpoint)
            headers = {**egress._request_headers(None, types), "host": endpoint.authority}
            if content is not None:
                headers.update({"content-type": content_type, "content-length": str(len(content))})
            prefix = "/file/bot" if reading_photo else "/bot"
            async with egress._pinned_exchange(
                endpoint,
                addresses,
                ssl_context=httpcore.default_ssl_context(),
                method=method,
                url=f"{_ORIGIN}{prefix}{secret}{endpoint.target}",
                headers=headers,
                content=content,
                timeout_seconds=timeout,
            ) as response:
                if response.status != 200:
                    raise EditorialBotTransportError("Telegram отклонил запрос бота редакции")
                result = await egress._read_response(response, endpoint, types, limit)
                if secret.encode() in result.body:
                    raise EditorialBotTransportError("Некорректный ответ Telegram")
                return result
    except (
        TimeoutError,
        httpcore.TimeoutException,
        httpcore.NetworkError,
        httpcore.ProtocolError,
        httpcore.UnsupportedProtocol,
        OSError,
        ValueError,
        egress.ExternalRequestError,
    ):
        raise EditorialBotTransportError("Не удалось получить ответ Telegram") from None
    finally:
        egress._EXTERNAL_REQUEST.reset(log_context)


def _json_result(response: egress.ExternalResponse) -> object:
    try:
        result = json.loads(response.body)
    except (ValueError, RecursionError):
        raise EditorialBotTransportError("Некорректный ответ Telegram") from None
    if not isinstance(result, dict) or result.get("ok") is not True or "result" not in result:
        raise EditorialBotTransportError("Telegram отклонил запрос бота редакции")
    return result["result"]


def _identifier(value: str) -> str:
    if not 1 <= len(value) <= 1024 or not value.isascii() or not value.isprintable():
        raise EditorialBotTransportError("Некорректный идентификатор Telegram")
    return value


def _validated_photo(content: bytes, media_type: str | None) -> str:
    if not 0 < len(content) <= MAX_IMAGE_BYTES:
        raise EditorialBotTransportError("Размер изображения должен быть не более 5 МиБ")
    try:
        return validate_image(content, media_type)
    except InvalidDraftImage:
        raise EditorialBotTransportError("Не удалось прочитать изображение PNG или JPEG") from None


async def read_telegram_photo(token: SecretStr, file_id: str) -> tuple[bytes, str]:
    metadata = _json_result(
        await _exchange(
            token,
            method="POST",
            path="/getFile",
            content=json.dumps({"file_id": _identifier(file_id)}).encode(),
        )
    )
    if not isinstance(metadata, dict):
        raise EditorialBotTransportError("Telegram не вернул данные изображения")
    path, size = metadata.get("file_path"), metadata.get("file_size")
    if not isinstance(path, str) or len(path) > 512 or not _FILE_PATH.fullmatch(path):
        raise EditorialBotTransportError("Telegram не вернул путь к изображению")
    if size is not None and (type(size) is not int or not 0 < size <= MAX_IMAGE_BYTES):
        raise EditorialBotTransportError("Размер изображения должен быть не более 5 МиБ")

    result = await _exchange(token, method="GET", path=f"/{path}")
    if size is not None and len(result.body) != size:
        raise EditorialBotTransportError("Размер файла отличается от ответа Telegram")
    media_type = result.content_type
    if media_type == "application/octet-stream":
        if result.body.startswith(b"\x89PNG\r\n\x1a\n"):
            media_type = "image/png"
        elif result.body.startswith(b"\xff\xd8\xff"):
            media_type = "image/jpeg"
    return result.body, _validated_photo(result.body, media_type)


def _require_private_chat(chat_id: int) -> None:
    if type(chat_id) is not int or not 0 < chat_id <= MAX_TELEGRAM_USER_ID:
        raise EditorialBotTransportError("Для предпросмотра нужен личный чат редактора")


async def _send_private_photo(
    token: SecretStr, parameters: dict[str, JsonValue], photo: TelegramPhoto
) -> object:
    extension = _EXTENSIONS[_validated_photo(photo.content, photo.media_type)]
    boundary = uuid4().hex
    fields = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii")
        + (value if isinstance(value, str) else json.dumps(value)).encode("utf-8")
        + b"\r\n"
        for name, value in parameters.items()
    ]
    file_header = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; '
        f'filename="image.{extension}"\r\nContent-Type: {photo.media_type}\r\n\r\n'
    ).encode("ascii")
    return _json_result(
        await _exchange(
            token,
            method="POST",
            path="/sendPhoto",
            content=b"".join(
                (*fields, file_header, photo.content, f"\r\n--{boundary}--\r\n".encode("ascii"))
            ),
            content_type=f"multipart/form-data; boundary={boundary}",
        )
    )


def _preview_message_id(result: object, chat_id: int, *, has_photo: bool) -> int:
    if isinstance(result, dict):
        chat, message_id, photos = result.get("chat"), result.get("message_id"), result.get("photo")
        if (
            isinstance(chat, dict)
            and type(chat.get("id")) is int
            and chat["id"] == chat_id
            and chat.get("type") == "private"
            and type(message_id) is int
            and message_id > 0
            and (not has_photo or (isinstance(photos, list) and photos))
        ):
            return message_id
    raise EditorialBotTransportError("Telegram не подтвердил показ предпросмотра")


async def send_private_preview(
    token: SecretStr, chat_id: int, content: bytes, media_type: str
) -> int:
    _require_private_chat(chat_id)
    result = await _send_private_photo(
        token, {"chat_id": chat_id}, TelegramPhoto(media_type, content)
    )
    return _preview_message_id(result, chat_id, has_photo=True)


async def send_private_post_preview(
    token: SecretStr,
    chat_id: int,
    post: RenderedTelegramPost,
    *,
    photo: TelegramPhoto | None = None,
    reply_markup: JsonValue = None,
) -> int:
    _require_private_chat(chat_id)
    if post.has_photo != (photo is not None):
        raise EditorialBotTransportError("Фото предпросмотра отличается от фото поста")
    parameters = {"chat_id": chat_id, **post.parameters()}
    if reply_markup is not None:
        parameters["reply_markup"] = reply_markup
    if photo is not None:
        result = await _send_private_photo(token, parameters, photo)
    else:
        result = _json_result(
            await _exchange(
                token, method="POST", path="/sendMessage", content=json.dumps(parameters).encode()
            )
        )
    if not isinstance(result, dict) or not post.matches(result):
        raise EditorialBotTransportError("Telegram вернул другой текст предпросмотра")
    return _preview_message_id(result, chat_id, has_photo=post.has_photo)


async def send_private_notice(
    token: SecretStr, chat_id: int, answer: Mapping[str, JsonValue]
) -> None:
    _require_private_chat(chat_id)
    if answer.get("method") != "sendMessage" or answer.get("chat_id") != chat_id:
        raise EditorialBotTransportError("В личный чат можно отправить только его карточку")
    parameters = {key: value for key, value in answer.items() if key != "method"}
    result = _json_result(
        await _exchange(
            token, method="POST", path="/sendMessage", content=json.dumps(parameters).encode()
        )
    )
    _preview_message_id(result, chat_id, has_photo=False)


async def read_private_chat_username(token: SecretStr, chat_id: int) -> str | None:
    _require_private_chat(chat_id)
    result = _json_result(
        await _exchange(
            token, method="POST", path="/getChat", content=json.dumps({"chat_id": chat_id}).encode()
        )
    )
    if (
        not isinstance(result, dict)
        or type(result.get("id")) is not int
        or result.get("id") != chat_id
        or result.get("type") != "private"
    ):
        raise EditorialBotTransportError("Telegram не подтвердил личный чат")
    username = result.get("username")
    return username if isinstance(username, str) else None


async def acknowledge_callback(token: SecretStr, callback_query_id: str) -> None:
    result = _json_result(
        await _exchange(
            token,
            method="POST",
            path="/answerCallbackQuery",
            content=json.dumps({"callback_query_id": _identifier(callback_query_id)}).encode(),
        )
    )
    if result is not True:
        raise EditorialBotTransportError("Telegram не подтвердил обработку кнопки")


async def edit_private_card(
    token: SecretStr, chat_id: int, message_id: int, answer: Mapping[str, JsonValue]
) -> None:
    markup = answer.get("reply_markup")
    if (
        type(chat_id) is not int
        or not 0 < chat_id <= MAX_TELEGRAM_USER_ID
        or type(message_id) is not int
        or not 0 < message_id <= 2**63 - 1
        or answer.get("method") != "sendMessage"
        or type(answer.get("chat_id")) is not int
        or answer["chat_id"] != chat_id
        or not isinstance(answer.get("text"), str)
        or not answer["text"]
        or (markup is not None and not (isinstance(markup, dict) and "inline_keyboard" in markup))
    ):
        raise EditorialBotTransportError("Обновить можно только карточку в личном чате")
    payload = {field: answer[field] for field in _EDIT_FIELDS if field in answer}
    payload.update(chat_id=chat_id, message_id=message_id)
    result = _json_result(
        await _exchange(
            token, method="POST", path="/editMessageText", content=json.dumps(payload).encode()
        )
    )
    if isinstance(result, dict):
        chat = result.get("chat")
        if (
            isinstance(chat, dict)
            and type(chat.get("id")) is int
            and chat["id"] == chat_id
            and chat.get("type") == "private"
            and type(result.get("message_id")) is int
            and result["message_id"] == message_id
        ):
            return
    raise EditorialBotTransportError("Telegram не подтвердил обновление карточки")
