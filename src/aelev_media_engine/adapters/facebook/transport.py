import asyncio
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Literal
from urllib.parse import urlencode
from uuid import uuid4

import httpcore
from pydantic import JsonValue, SecretStr

from aelev_media_engine.editorial.images import MAX_IMAGE_BYTES
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security import egress
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse

FACEBOOK_GRAPH_ORIGIN = "https://graph.facebook.com"
FACEBOOK_GRAPH_VERSION = "v27.0"
_NUMERIC_ID = r"[1-9][0-9]{0,29}"
_READ_PATH = re.compile(rf"/(?:me|{_NUMERIC_ID}(?:_{_NUMERIC_ID}|/feed)?)")
_WRITE_PATH = re.compile(rf"/{_NUMERIC_ID}/(feed|photos)")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{16,4000}", re.ASCII)
_READ_FIELDS = frozenset({"fields", "since", "until", "limit"})
_PHOTO_FIELDS = frozenset({"caption", "published"})
_FEED_FIELDS = frozenset({"message", "link", "published"})
_IMAGE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg"}


class FacebookGraphError(RuntimeError):
    def __init__(
        self,
        status_code: int,
        *,
        code: int | None = None,
        subcode: int | None = None,
        transient: bool = False,
        retry_at: datetime | None = None,
    ) -> None:
        super().__init__("facebook_graph_error")
        self.status_code = status_code
        self.code = code
        self.subcode = subcode
        self.transient = transient
        self.retry_at = retry_at


def _multipart(data: Mapping[str, str], photo: tuple[bytes, str]) -> tuple[bytes, str]:
    content, media_type = photo
    extension = _IMAGE_EXTENSIONS.get(media_type)
    if (
        extension is None
        or not isinstance(content, bytes)
        or not 0 < len(content) <= MAX_IMAGE_BYTES
    ):
        raise ExternalRequestError("invalid_publication_request")
    boundary = uuid4().hex
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii")
        + value.encode("utf-8")
        + b"\r\n"
        for name, value in data.items()
    ]
    parts.extend(
        (
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="source"; '
                f'filename="image.{extension}"\r\nContent-Type: {media_type}\r\n\r\n'
            ).encode("ascii"),
            content,
            f"\r\n--{boundary}--\r\n".encode("ascii"),
        )
    )
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _retry_at(headers: Mapping[str, str]) -> datetime | None:
    value = headers.get("retry-after", "")
    now = utc_now()
    if 0 < len(value) <= 8 and value.isascii() and value.isdecimal():
        return now + timedelta(seconds=max(1, int(value)))
    if 0 < len(value) <= 64:
        try:
            date = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if date.utcoffset() is not None:
            return max(now + timedelta(seconds=1), date.astimezone(UTC))
    return None


def _decoded_response(result: ExternalResponse, secret: str) -> dict[str, JsonValue]:
    if secret.encode("ascii") in result.body:
        raise ExternalRequestError("unsupported_response")
    try:
        payload = json.loads(result.body) if result.body else {}
    except (ValueError, RecursionError):
        raise ExternalRequestError("unsupported_response") from None
    if not isinstance(payload, dict):
        raise ExternalRequestError("unsupported_response")
    if result.status_code >= 400 or "error" in payload:
        raw_error = payload.get("error")
        error = raw_error if isinstance(raw_error, dict) else {}
        code = error.get("code")
        subcode = error.get("error_subcode")
        raise FacebookGraphError(
            result.status_code,
            code=code if type(code) is int else None,
            subcode=subcode if type(subcode) is int else None,
            transient=error.get("is_transient") is True,
            retry_at=_retry_at(result.headers),
        )
    if not payload:
        raise ExternalRequestError("unsupported_response")
    return payload


async def facebook_graph(
    method: Literal["GET", "POST"],
    path: str,
    token: SecretStr,
    *,
    params: Mapping[str, str] | None = None,
    data: Mapping[str, str] | None = None,
    photo: tuple[bytes, str] | None = None,
) -> dict[str, JsonValue]:
    """Отправить запрос в Graph API через закреплённое HTTPS-соединение."""
    body = None
    content_type = None
    if method == "GET":
        if not _READ_PATH.fullmatch(path) or data is not None or photo is not None:
            raise ExternalRequestError("invalid_publication_request")
        if params:
            if params.keys() - _READ_FIELDS:
                raise ExternalRequestError("invalid_publication_request")
            path += "?" + urlencode(params)
    elif method == "POST":
        match = _WRITE_PATH.fullmatch(path)
        if not match or params is not None or data is None:
            raise ExternalRequestError("invalid_publication_request")
        if match[1] == "photos":
            if photo is None or data.keys() - _PHOTO_FIELDS:
                raise ExternalRequestError("invalid_publication_request")
            body, content_type = _multipart(data, photo)
        else:
            if photo is not None or data.keys() - _FEED_FIELDS:
                raise ExternalRequestError("invalid_publication_request")
            body = json.dumps(dict(data), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            content_type = "application/json"
        max_body_bytes = egress._MAX_PUBLICATION_BYTES + (MAX_IMAGE_BYTES if photo else 0)
        if len(body) > max_body_bytes:
            raise ExternalRequestError("invalid_publication_request")
    else:
        raise ExternalRequestError("invalid_publication_request")

    secret = token.get_secret_value()
    if not _TOKEN.fullmatch(secret):
        raise ExternalRequestError("credential_unavailable")
    endpoint = egress._parse_endpoint(f"{FACEBOOK_GRAPH_ORIGIN}/{FACEBOOK_GRAPH_VERSION}{path}")
    types = frozenset({"application/json"})
    headers = {
        **egress._request_headers(None, types),
        "host": endpoint.authority,
        "authorization": f"Bearer {secret}",
    }
    if body is not None and content_type is not None:
        headers.update({"content-type": content_type, "content-length": str(len(body))})
    timeout = 12.0 if photo is not None else 8.0
    log_context = egress._EXTERNAL_REQUEST.set(True)
    try:
        async with asyncio.timeout(timeout):
            addresses = await egress._addresses(endpoint)
            async with egress._pinned_exchange(
                endpoint,
                addresses,
                ssl_context=httpcore.default_ssl_context(),
                method=method,
                url=endpoint.url,
                headers=headers,
                content=body,
                timeout_seconds=timeout,
            ) as response:
                if response.status in egress._REDIRECTS:
                    raise ExternalRequestError("too_many_redirects")
                if response.status >= 500:
                    raise ExternalRequestError("unsupported_response")
                result = await egress._read_response(
                    response, endpoint, types, 262_144, read_error_body=True
                )
                return _decoded_response(result, secret)
    except (TimeoutError, httpcore.TimeoutException):
        raise ExternalRequestError("timeout") from None
    except (httpcore.NetworkError, httpcore.ProtocolError, OSError):
        raise ExternalRequestError("network_failed") from None
    finally:
        egress._EXTERNAL_REQUEST.reset(log_context)
