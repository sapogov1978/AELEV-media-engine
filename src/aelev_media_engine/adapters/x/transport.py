import asyncio
import base64
import json
import re
from collections.abc import Mapping
from datetime import datetime
from email.utils import parsedate_to_datetime

import httpcore
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.images import MAX_IMAGE_BYTES
from aelev_media_engine.security import egress
from aelev_media_engine.security.credentials import CredentialVault
from aelev_media_engine.security.egress import (
    CredentialReference,
    ExternalRequestError,
    ExternalResponse,
)

X_ORIGIN = "https://api.x.com"
_POST_ID = re.compile(r"[1-9][0-9]{0,19}")
_GET_FIELDS = "?tweet.fields=author_id,created_at,entities,attachments"


def valid_id(value: object) -> bool:
    return isinstance(value, str) and _POST_ID.fullmatch(value) is not None


def rate_reset(headers: Mapping[str, str], now: datetime) -> int:
    # An explicit 429 confirms that X rejected this creation request.
    # Without a reset header, wait at least the typical 15-minute window.
    earliest = int(now.timestamp()) + 1
    deadlines = []
    for name, relative in (("retry-after", True), ("x-rate-limit-reset", False)):
        raw = headers.get(name, "")
        if raw.isascii() and raw.isdecimal() and len(raw) <= 11:
            deadline = int(raw) + (int(now.timestamp()) if relative else 0)
            deadlines.append(max(earliest, deadline))
        elif relative and 0 < len(raw) < 64:
            try:
                http_date = parsedate_to_datetime(raw)
                if http_date.utcoffset() is not None:
                    deadlines.append(max(earliest, int(http_date.timestamp())))
            except (TypeError, ValueError, OverflowError):
                pass
    return max(deadlines, default=int(now.timestamp()) + 900)


class XTransport:
    def __init__(self, vault: CredentialVault, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._vault = vault
        self._sessions = sessions

    async def _request(
        self, credential: CredentialReference, path: str, content: bytes | None = None
    ) -> ExternalResponse:
        if (
            credential.origin != X_ORIGIN
            or credential.scope.provider != "x"
            or credential.scope.operation != "publish"
            or credential.revision is None
        ):
            raise ExternalRequestError("credential_scope")
        endpoint = egress._parse_endpoint(X_ORIGIN + path)
        if endpoint.origin != X_ORIGIN:
            raise ExternalRequestError("credential_origin")
        types = frozenset({"application/json"})
        log_context = egress._EXTERNAL_REQUEST.set(True)
        try:
            async with asyncio.timeout(15):
                addresses = await egress._addresses(endpoint)
                async with self._sessions() as session:
                    auth = await egress._authorization(
                        credential.scope, credential, self._vault, session
                    )
                headers = {
                    **egress._request_headers(None, types),
                    "host": endpoint.authority,
                    "authorization": auth,
                }
                if content is not None:
                    headers.update(
                        {"content-type": "application/json", "content-length": str(len(content))}
                    )
                async with egress._pinned_exchange(
                    endpoint,
                    addresses,
                    ssl_context=httpcore.default_ssl_context(),
                    method="GET" if content is None else "POST",
                    url=endpoint.url,
                    headers=headers,
                    content=content,
                    timeout_seconds=15,
                ) as response:
                    if response.status in egress._REDIRECTS:
                        raise ExternalRequestError("too_many_redirects")
                    result = await egress._read_response(response, endpoint, types, 131_072)
                    safe_headers = dict(result.headers)
                    reset = egress._header_values(response, b"x-rate-limit-reset")
                    if len(reset) == 1 and len(reset[0]) <= 11 and reset[0].isdigit():
                        safe_headers["x-rate-limit-reset"] = reset[0].decode("ascii")
                    return ExternalResponse(
                        result.status_code,
                        result.content_type,
                        safe_headers,
                        result.body,
                        result.url,
                    )
        except (TimeoutError, httpcore.TimeoutException):
            raise ExternalRequestError("timeout") from None
        except (httpcore.NetworkError, httpcore.ProtocolError, OSError):
            raise ExternalRequestError("network_failed") from None
        finally:
            egress._EXTERNAL_REQUEST.reset(log_context)

    async def create(
        self, credential: CredentialReference, text: str, media_id: str | None
    ) -> ExternalResponse:
        data: dict[str, object] = {"text": text}
        if media_id is not None:
            if not valid_id(media_id):
                raise ExternalRequestError("invalid_publication_request")
            data["media"] = {"media_ids": [media_id]}
        return await self._request(credential, "/2/tweets", json.dumps(data).encode())

    async def get(self, credential: CredentialReference, post_id: str) -> ExternalResponse:
        if not valid_id(post_id):
            raise ExternalRequestError("invalid_publication_request")
        return await self._request(credential, "/2/tweets/" + post_id + _GET_FIELDS)

    async def upload(self, credential: CredentialReference, image: bytes) -> ExternalResponse:
        if not 0 < len(image) <= MAX_IMAGE_BYTES:
            raise ExternalRequestError("invalid_publication_request")
        payload = {
            "media_category": "tweet_image",
            "media": base64.b64encode(image).decode("ascii"),
        }
        return await self._request(credential, "/2/media/upload", json.dumps(payload).encode())
