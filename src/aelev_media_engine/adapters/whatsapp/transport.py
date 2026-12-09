import asyncio
import json
import re
from base64 import b64encode
from urllib.parse import quote

import httpcore
from pydantic import SecretStr

from aelev_media_engine.adapters.whatsapp import INVITE_CODE_PATTERN, NEWSLETTER_ID_PATTERN
from aelev_media_engine.editorial.images import IMAGE_MEDIA_TYPES, MAX_IMAGE_BYTES
from aelev_media_engine.security import egress
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse

ORIGIN = "https://gate.whapi.cloud"
_NEWSLETTER_ID = re.compile(NEWSLETTER_ID_PATTERN)
_INVITE_CODE = re.compile(INVITE_CODE_PATTERN)
_MESSAGE_KEY = re.compile(r"[A-Za-z0-9._]{4,30}-[A-Za-z0-9._]{4,30}(?:-[A-Za-z0-9._]{2,30}){0,2}")
_JSON = frozenset({"application/json"})


async def _request(
    token: SecretStr, path: str, payload: dict[str, object] | None = None
) -> ExternalResponse:
    endpoint = egress._parse_endpoint(ORIGIN + path)
    if endpoint.origin != ORIGIN:
        raise ExternalRequestError("credential_origin")
    secret = token.get_secret_value()
    if not egress._valid_header(secret) or any(c.isspace() for c in secret):
        raise ExternalRequestError("credential_unavailable")
    headers = {
        **egress._request_headers(None, _JSON),
        "host": endpoint.authority,
        "authorization": f"Bearer {secret}",
    }
    content = b""
    if payload is not None:
        content = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        headers.update({"content-type": "application/json", "content-length": str(len(content))})
    log_context = egress._EXTERNAL_REQUEST.set(True)
    try:
        async with asyncio.timeout(20):
            addresses = await egress._addresses(endpoint)
            async with egress._pinned_exchange(
                endpoint,
                addresses,
                ssl_context=httpcore.default_ssl_context(),
                method="GET" if payload is None else "POST",
                url=endpoint.url,
                headers=headers,
                content=content,
                timeout_seconds=15,
            ) as response:
                result = await egress._read_response(
                    response, endpoint, _JSON, 2_097_152, read_error_body=True
                )
                if secret.encode() in result.body:
                    raise ExternalRequestError("unsupported_response")
                return result
    except (TimeoutError, httpcore.TimeoutException):
        raise ExternalRequestError("timeout") from None
    except (httpcore.NetworkError, httpcore.ProtocolError, OSError, ValueError):
        raise ExternalRequestError("network_failed") from None
    finally:
        egress._EXTERNAL_REQUEST.reset(log_context)


def _channel_path(newsletter_id: str) -> str:
    if not _NEWSLETTER_ID.fullmatch(newsletter_id):
        raise ValueError("Укажите ID канала WhatsApp")
    return "/newsletters/" + quote(newsletter_id, safe="")


async def newsletter_by_invite(token: SecretStr, invite_code: str) -> ExternalResponse:
    if not _INVITE_CODE.fullmatch(invite_code):
        raise ValueError("Проверьте ссылку на канал WhatsApp")
    return await _request(token, "/newsletters/link/" + invite_code)


async def newsletter_history(token: SecretStr, newsletter_id: str) -> ExternalResponse:
    return await _request(token, _channel_path(newsletter_id) + "/messages?count=100")


async def message_by_id(token: SecretStr, message_id: str) -> ExternalResponse | None:
    if not _MESSAGE_KEY.fullmatch(message_id):
        return None
    return await _request(token, "/messages/" + message_id)


async def send_newsletter_post(
    token: SecretStr, newsletter_id: str, text: str, photo: tuple[str, bytes] | None
) -> ExternalResponse:
    if not _NEWSLETTER_ID.fullmatch(newsletter_id) or not text.strip():
        raise ValueError("Проверьте канал и текст публикации")
    if photo is None:
        return await _request(
            token, "/messages/text", {"to": newsletter_id, "body": text, "no_link_preview": True}
        )
    media_type, content = photo
    if media_type not in IMAGE_MEDIA_TYPES.values() or not 0 < len(content) <= MAX_IMAGE_BYTES:
        raise ValueError("Проверьте формат и размер изображения")
    extension = "jpg" if media_type == "image/jpeg" else "png"
    media = f"data:{media_type};name=photo.{extension};base64," + b64encode(content).decode("ascii")
    return await _request(
        token,
        "/messages/image",
        {"to": newsletter_id, "caption": text, "media": media, "no_encode": True},
    )


def _read_json_object(response: ExternalResponse) -> dict[str, object]:
    if response.status_code in {401, 403}:
        raise ExternalRequestError("credential_unavailable")
    if response.status_code != 200:
        raise ExternalRequestError("unsupported_response")
    try:
        value = json.loads(response.body)
    except (ValueError, RecursionError):
        raise ExternalRequestError("unsupported_response") from None
    if not isinstance(value, dict):
        raise ExternalRequestError("unsupported_response")
    return value


def _same_message(message: object, newsletter_id: str, message_id: str) -> bool:
    return (
        isinstance(message, dict)
        and message.get("id") == message_id
        and message.get("chat_id") == newsletter_id
        and message.get("from_me") is True
    )


async def find_newsletter_message(
    token: SecretStr, newsletter_id: str, message_id: str
) -> dict[str, object] | None:
    if not _NEWSLETTER_ID.fullmatch(newsletter_id):
        raise ValueError("Укажите ID канала WhatsApp")
    response = await message_by_id(token, message_id)
    if response is not None and response.status_code != 404:
        message = _read_json_object(response)
        if _same_message(message, newsletter_id, message_id) and message.get("status") is not None:
            return message
    history = _read_json_object(await newsletter_history(token, newsletter_id))
    messages = history.get("messages")
    if not isinstance(messages, list):
        raise ExternalRequestError("unsupported_response")
    for message in messages:
        if isinstance(message, dict) and _same_message(message, newsletter_id, message_id):
            return message
    return None
