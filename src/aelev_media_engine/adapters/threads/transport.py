import asyncio
import json
import re
from collections.abc import Mapping
from urllib.parse import urlencode

import httpcore
from pydantic import SecretStr

from aelev_media_engine.security import egress
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse

ORIGIN = "https://graph.threads.com"
VERSION = "/v1.0"
_ID = re.compile(r"[1-9][0-9]{0,23}", re.ASCII)
_TYPES = frozenset({"application/json"})


def identifier(value: object) -> str | None:
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def secret_value(value: SecretStr) -> str:
    raw = value.get_secret_value()
    if not 0 < len(raw) <= 4096 or not all(33 <= ord(char) <= 126 for char in raw):
        raise ValueError("Проверьте данные доступа Threads")
    return raw


def json_object(response: ExternalResponse) -> dict[str, object]:
    try:
        data = json.loads(response.body)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


async def request(
    path: str,
    *,
    token: SecretStr | None = None,
    params: Mapping[str, str] | None = None,
    form: Mapping[str, str] | None = None,
) -> ExternalResponse:
    endpoint = egress._parse_endpoint(ORIGIN + path)
    if endpoint.origin != ORIGIN:
        raise ExternalRequestError("credential_origin")
    headers = {
        **egress._request_headers(None, _TYPES),
        "host": endpoint.authority,
    }
    if token is not None:
        headers["authorization"] = "Bearer " + secret_value(token)
    content = urlencode(form).encode("ascii") if form is not None else None
    if content is not None:
        headers["content-type"] = "application/x-www-form-urlencoded"
        headers["content-length"] = str(len(content))
    url = endpoint.url + ("?" + urlencode(params) if params else "")
    marker = egress._EXTERNAL_REQUEST.set(True)
    try:
        async with (
            asyncio.timeout(8),
            egress._pinned_exchange(
                endpoint,
                await egress._addresses(endpoint),
                ssl_context=httpcore.default_ssl_context(),
                method="POST" if content is not None else "GET",
                url=url,
                headers=headers,
                content=content,
                timeout_seconds=8,
            ) as response,
        ):
            if response.status in egress._REDIRECTS:
                raise ExternalRequestError("too_many_redirects")
            return await egress._read_response(
                response, endpoint, _TYPES, 131_072, read_error_body=True
            )
    except (TimeoutError, httpcore.TimeoutException):
        raise ExternalRequestError("timeout") from None
    except (httpcore.NetworkError, httpcore.ProtocolError, OSError):
        raise ExternalRequestError("network_failed") from None
    finally:
        egress._EXTERNAL_REQUEST.reset(marker)
