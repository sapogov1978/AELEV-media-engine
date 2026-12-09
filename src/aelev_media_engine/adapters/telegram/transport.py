import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID, uuid4

import httpcore
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.security import egress
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault
from aelev_media_engine.security.egress import (
    CredentialReference,
    ExternalRequestError,
    ExternalResponse,
)

type TelegramMethod = Literal[
    "getChat", "getMe", "getChatMember", "getChatMemberCount", "sendMessage", "sendPhoto"
]

TELEGRAM_BOT_ORIGIN = "https://api.telegram.org"
_TELEGRAM_SEND_METHODS = frozenset({"sendMessage", "sendPhoto"})
_TELEGRAM_METHODS = _TELEGRAM_SEND_METHODS | {
    "getChat",
    "getMe",
    "getChatMember",
    "getChatMemberCount",
}
_MAX_TELEGRAM_PHOTO_BYTES = 5 * 1024 * 1024
_TELEGRAM_PHOTO_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg"}
_TELEGRAM_TOKEN = re.compile(r"[1-9][0-9]{0,18}:[A-Za-z0-9_-]{20,128}")


@dataclass(frozen=True, slots=True)
class TelegramPhoto:
    media_type: str
    content: bytes = field(repr=False)


def _telegram_photo_body(content: bytes, photo: TelegramPhoto) -> tuple[bytes, str]:
    try:
        params = json.loads(content)
    except ValueError:
        raise ExternalRequestError("invalid_publication_request") from None
    extension = _TELEGRAM_PHOTO_EXTENSIONS.get(photo.media_type)
    if (
        extension is None
        or not isinstance(photo.content, bytes)
        or not 0 < len(photo.content) <= _MAX_TELEGRAM_PHOTO_BYTES
        or not isinstance(params, dict)
        or params.keys() - {"chat_id", "caption", "caption_entities"}
        or type(params.get("chat_id")) is not int
        or params["chat_id"] >= 0
        or not isinstance(params.get("caption"), str)
    ):
        raise ExternalRequestError("invalid_publication_request")
    try:
        caption = params["caption"].encode("utf-8")
    except UnicodeEncodeError:
        raise ExternalRequestError("invalid_publication_request") from None
    fields = [("chat_id", str(params["chat_id"]).encode("ascii")), ("caption", caption)]
    if "caption_entities" in params:
        entities = params["caption_entities"]
        if not isinstance(entities, list) or len(entities) != 1:
            raise ExternalRequestError("invalid_publication_request")
        entity = entities[0]
        if (
            not isinstance(entity, dict)
            or entity.keys() != {"type", "offset", "length"}
            or entity["type"] != "bold"
            or type(entity["offset"]) is not int
            or entity["offset"] != 0
            or type(entity["length"]) is not int
            or not 0 < entity["length"] <= len(params["caption"].encode("utf-16-le")) // 2
        ):
            raise ExternalRequestError("invalid_publication_request")
        fields.append(("caption_entities", json.dumps(entities).encode("ascii")))
    boundary = uuid4().hex
    field_parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii")
        + value
        + b"\r\n"
        for name, value in fields
    ]
    body = b"".join(
        (
            *field_parts,
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; '
                f'filename="image.{extension}"\r\nContent-Type: {photo.media_type}\r\n\r\n'
            ).encode("ascii"),
            photo.content,
            f"\r\n--{boundary}--\r\n".encode("ascii"),
        )
    )
    return body, f"multipart/form-data; boundary={boundary}"


async def request_telegram_bot(
    method: TelegramMethod,
    content: bytes,
    *,
    scope: CredentialScope,
    credential_ref: CredentialReference | None = None,
    vault: CredentialVault | None = None,
    credential_sessions: async_sessionmaker[AsyncSession] | None = None,
    setup_token: SecretStr | None = None,
    attempt_id: UUID | None = None,
    photo: TelegramPhoto | None = None,
    report_refusal: bool = False,
) -> ExternalResponse:
    """Запросить разрешённый метод Bot API через закреплённый HTTPS-адрес."""
    if scope.provider != "telegram" or scope.operation != "publish":
        raise ExternalRequestError("credential_scope")
    if (
        method not in _TELEGRAM_METHODS
        or not isinstance(content, bytes)
        or not 0 < len(content) <= egress._MAX_PUBLICATION_BYTES
        or ((method == "sendPhoto") != (photo is not None))
        or (
            method in _TELEGRAM_SEND_METHODS
            and (setup_token is not None or not isinstance(attempt_id, UUID))
        )
    ):
        raise ExternalRequestError("invalid_publication_request")
    if credential_ref is None:
        if not isinstance(setup_token, SecretStr):
            raise ExternalRequestError("credential_unavailable")
    else:
        if credential_ref.scope != scope:
            raise ExternalRequestError("credential_scope")
        if credential_ref.origin != TELEGRAM_BOT_ORIGIN:
            raise ExternalRequestError("credential_origin")
        if setup_token is not None or vault is None or credential_sessions is None:
            raise ExternalRequestError("credential_unavailable")
    endpoint = egress._parse_endpoint(f"{TELEGRAM_BOT_ORIGIN}/{method}")
    types = frozenset({"application/json"})
    content_type = "application/json"
    timeout = 12.0 if photo is not None else 5.0
    if photo is not None:
        content, content_type = _telegram_photo_body(content, photo)
    request_headers = {
        **egress._request_headers(None, types),
        "host": endpoint.authority,
        "content-type": content_type,
        "content-length": str(len(content)),
    }
    log_context = egress._EXTERNAL_REQUEST.set(True)
    try:
        async with asyncio.timeout(timeout):
            addresses = await egress._addresses(endpoint)
            secret = setup_token
            if credential_ref is not None and credential_sessions is not None:
                async with credential_sessions() as session:
                    secret = await egress._resolve_credential(scope, credential_ref, vault, session)
            if secret is None:
                raise ExternalRequestError("credential_unavailable")
            token = secret.get_secret_value()
            if _TELEGRAM_TOKEN.fullmatch(token) is None:
                raise ExternalRequestError("credential_unavailable")
            token_bytes = token.encode("ascii")
            if token_bytes in content:
                raise ExternalRequestError("invalid_publication_request")
            async with egress._pinned_exchange(
                endpoint,
                addresses,
                ssl_context=httpcore.default_ssl_context(),
                method="POST",
                url=f"{endpoint.origin}/bot{token}{endpoint.target}",
                headers=request_headers,
                content=content,
                timeout_seconds=timeout,
            ) as response:
                if response.status in egress._REDIRECTS:
                    raise ExternalRequestError("too_many_redirects")
                result = await egress._read_response(
                    response,
                    endpoint,
                    types,
                    131_072,
                    read_error_body=report_refusal and response.status in (400, 401, 403, 429),
                )
                if token_bytes in result.body:
                    raise ExternalRequestError("unsupported_response")
                return ExternalResponse(
                    result.status_code, result.content_type, {}, result.body, result.url
                )
    except (TimeoutError, httpcore.TimeoutException):
        raise ExternalRequestError("timeout") from None
    except (
        httpcore.NetworkError,
        httpcore.ProtocolError,
        httpcore.UnsupportedProtocol,
        OSError,
        ValueError,
    ):
        raise ExternalRequestError("network_failed") from None
    finally:
        egress._EXTERNAL_REQUEST.reset(log_context)
