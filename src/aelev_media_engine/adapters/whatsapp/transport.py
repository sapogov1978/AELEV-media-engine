import asyncio
import ipaddress
import json
from base64 import b64encode
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from uuid import UUID

import httpcore
from pydantic import SecretStr

from aelev_media_engine.runtime_environment import runtime_environment
from aelev_media_engine.security import egress
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse


def gateway_config() -> tuple[str, str]:
    env = runtime_environment()
    origin = env.get("AELEV_MEDIA_WHATSAPP_WEB_URL", "").rstrip("/")
    secret = env.get("AELEV_MEDIA_WHATSAPP_WEB_SECRET", "")
    try:
        if not secret and (location := env.get("AELEV_MEDIA_WHATSAPP_WEB_SECRET_FILE")):
            secret = Path(location).read_text(encoding="ascii").strip()
        parsed = urlsplit(origin)
        host = parsed.hostname
        if (
            not host
            or parsed.scheme not in {"https", "http"}
            or parsed.path
            or parsed.query
            or parsed.fragment
            or parsed.username is not None
            or any(ord(ch) <= 32 or ord(ch) >= 127 or ch == "\\" for ch in origin)
            or not 0 < (parsed.port or 443) <= 65535
            or len(secret) < 32
            or not all(33 <= ord(ch) < 127 for ch in secret)
        ):
            raise ValueError
        if parsed.scheme == "http" and host not in {"localhost", "whatsapp-web"}:
            ip = ipaddress.ip_address(host)
            if not (ip.is_private or ip.is_loopback) or ip.is_unspecified or ip.is_multicast:
                raise ValueError
    except (ValueError, OSError):
        raise ExternalRequestError("credential_unavailable") from None
    return origin, secret


async def request(
    profile: SecretStr, path: str, payload: dict[str, object] | None = None
) -> ExternalResponse:
    origin, secret = gateway_config()
    try:
        session_id = UUID(profile.get_secret_value())
    except ValueError:
        raise ExternalRequestError("credential_unavailable") from None
    if not path.startswith("/v1/") or "#" in path:
        raise ValueError("Некорректный адрес службы WhatsApp Web")
    url = origin + path
    headers = {
        "authorization": "Bearer " + secret,
        "x-whatsapp-session": str(session_id),
        "accept": "application/json",
    }
    body = b""
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        headers["content-type"] = "application/json"
    marker = egress._EXTERNAL_REQUEST.set(True)
    try:
        async with asyncio.timeout(60), httpcore.AsyncConnectionPool() as pool:
            async with pool.stream(
                "POST" if payload is not None else "GET",
                url,
                headers=list(headers.items()),
                content=body,
            ) as response:
                # Служба может передавать QR-код. Ограничиваем объём до чтения всего ответа.
                result = bytearray()
                content_type = next(
                    (value for key, value in response.headers if key.lower() == b"content-type"),
                    b"",
                )
                if content_type.split(b";", 1)[0].lower().strip() != b"application/json":
                    raise ExternalRequestError("unsupported_response")
                async for chunk in response.aiter_stream():
                    if len(result) + len(chunk) > 1_048_576:
                        raise ExternalRequestError("response_too_large")
                    result.extend(chunk)
                return ExternalResponse(response.status, "application/json", {}, bytes(result), url)
    except (TimeoutError, httpcore.TimeoutException):
        raise ExternalRequestError("timeout") from None
    except (httpcore.NetworkError, httpcore.ProtocolError, OSError):
        raise ExternalRequestError("network_failed") from None
    finally:
        egress._EXTERNAL_REQUEST.reset(marker)


def as_object(response: ExternalResponse) -> dict[str, object]:
    try:
        data = json.loads(response.body)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


async def session_status(profile: SecretStr) -> ExternalResponse:
    return await request(profile, "/v1/session")


async def claim(profile: SecretStr) -> None:
    response = await request(profile, "/v1/session/claim", {})
    if response.status_code != 200 or as_object(response).get("status") != "claimed":
        raise ExternalRequestError("unsupported_response")


async def channels(profile: SecretStr, url: str | None = None) -> ExternalResponse:
    return await request(profile, "/v1/channels" + ("?" + urlencode({"url": url}) if url else ""))


async def send_post(
    profile: SecretStr,
    channel: str,
    url: str,
    attempt: UUID,
    text: str,
    image: tuple[str, bytes] | None,
) -> ExternalResponse:
    payload: dict[str, object] = {
        "channel_id": channel,
        "channel_url": url,
        "text": text,
        "request_id": str(attempt),
    }
    if image:
        mime, content = image
        payload["image"] = {"mime_type": mime, "data": b64encode(content).decode("ascii")}
    return await request(profile, "/v1/messages", payload)


async def lookup_post(
    profile: SecretStr, channel: str, url: str, attempt: UUID
) -> ExternalResponse:
    query = urlencode({"channel_id": channel, "channel_url": url})
    return await request(profile, f"/v1/messages/{attempt}?{query}")
