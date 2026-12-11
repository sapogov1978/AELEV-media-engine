import asyncio
import json
import re
from collections.abc import Mapping
from typing import Literal
from urllib.parse import unquote, urlsplit

import httpcore
from pydantic import JsonValue, SecretStr

from aelev_media_engine.editorial.images import IMAGE_MEDIA_TYPES, MAX_IMAGE_BYTES
from aelev_media_engine.security import egress
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse

LINKEDIN_API_VERSION = "202611"
_API = "https://api.linkedin.com"
_UPLOAD = "https://www.linkedin.com"
_ID = r"[1-9][0-9]{0,19}"
_COLON = r"(?::|%3[Aa])"
_POST_URN = rf"urn{_COLON}li{_COLON}(?:ugcPost|share){_COLON}{_ID}"
_ORG_URN = rf"urn{_COLON}li{_COLON}organization{_COLON}{_ID}"
_IMAGE_URN = rf"urn{_COLON}li{_COLON}image{_COLON}[A-Za-z0-9_-]{{1,120}}"
_POST_IDENTIFIER = re.compile(_POST_URN)
_ORG_SLUG = r"[a-z0-9](?:[a-z0-9-]{0,98}[a-z0-9])?"
_ACTION = (
    r"\(authorizationAction:\(organizationContentAuthorizationAction:"
    r"\(actionType:ORGANIC_SHARE_CREATE\)\)\)"
)
_READ_PATH = re.compile(
    rf"(?:"
    rf"/rest/organizations\?q=vanityName&vanityName={_ORG_SLUG}"
    rf"|/rest/organizationsLookup\?ids=List\({_ID}\)"
    rf"|/rest/organizationAuthorizations\?bq=authorizationActionsAndImpersonator"
    rf"&authorizationActions=List\({_ACTION}\)&start=[0-9]{{1,4}}&count=100"
    rf"|/rest/posts\?author={_ORG_URN}&q=author&count=1"
    rf"|/rest/posts/{_POST_URN}(?:\?viewContext=READER)?"
    rf"|/rest/images/{_IMAGE_URN}"
    rf"|/rest/networkSizes/{_ORG_URN}\?edgeType=COMPANY_FOLLOWED_BY_MEMBER"
    rf"|/rest/organizationalEntityShareStatistics\?q=organizationalEntity"
    rf"&organizationalEntity={_ORG_URN}"
    rf"&(?:shares=List\({_POST_URN}\)|ugcPosts(?:\[0\]|%5[Bb]0%5[Dd])={_POST_URN})"
    rf")"
)
_WRITE_PATHS = {"/rest/posts", "/rest/images?action=initializeUpload"}
_UPLOAD_PATH = re.compile(r"/dms-uploads/[A-Za-z0-9_-]{1,120}/uploaded-image/0")
_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]{16,4000}={0,2}", re.ASCII)
_TYPES = frozenset({"application/json"})


async def _exchange(
    endpoint: egress._Endpoint,
    method: str,
    token: SecretStr,
    content: bytes | None,
    media_type: str | None,
    *,
    read_json: bool,
    restli_method: str | None = None,
) -> ExternalResponse:
    secret = token.get_secret_value()
    if _TOKEN.fullmatch(secret) is None:
        raise ExternalRequestError("credential_unavailable")
    headers = {
        **egress._request_headers(None, _TYPES),
        "host": endpoint.authority,
        "authorization": f"Bearer {secret}",
    }
    if endpoint.origin == _API:
        headers.update(
            {"linkedin-version": LINKEDIN_API_VERSION, "x-restli-protocol-version": "2.0.0"}
        )
        if restli_method is not None:
            headers["x-restli-method"] = restli_method
    if content is not None and media_type is not None:
        headers.update({"content-type": media_type, "content-length": str(len(content))})

    timeout = 10.0 if method == "PUT" else 7.0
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
                content=content,
                timeout_seconds=timeout,
            ) as response:
                if response.status in egress._REDIRECTS:
                    raise ExternalRequestError("too_many_redirects")
                if response.status < 200 or 300 <= response.status < 400:
                    raise ExternalRequestError("unsupported_response")
                safe_headers = {}
                retry = egress._response_headers(response).get("retry-after")
                if retry is not None and secret not in retry:
                    safe_headers["retry-after"] = retry
                receipt = egress._header_values(response, b"x-restli-id")
                if (
                    endpoint.target == "/rest/posts"
                    and response.status == 201
                    and len(receipt) == 1
                ):
                    try:
                        value = receipt[0].decode("ascii")
                    except UnicodeError:
                        value = ""
                    if _POST_IDENTIFIER.fullmatch(value) and secret not in value:
                        safe_headers["x-restli-id"] = unquote(value)
                if not read_json or response.status >= 400:
                    public_url = endpoint.url.partition("?")[0]
                    return ExternalResponse(response.status, None, safe_headers, b"", public_url)
                result = await egress._read_response(response, endpoint, _TYPES, 262_144)
                if secret.encode("ascii") in result.body:
                    raise ExternalRequestError("unsupported_response")
                return ExternalResponse(
                    result.status_code, result.content_type, safe_headers, result.body, result.url
                )
    except (TimeoutError, httpcore.TimeoutException):
        raise ExternalRequestError("timeout") from None
    except (httpcore.NetworkError, httpcore.ProtocolError, OSError):
        raise ExternalRequestError("network_failed") from None
    finally:
        egress._EXTERNAL_REQUEST.reset(log_context)


async def linkedin_request(
    method: Literal["GET", "POST"],
    path: str,
    token: SecretStr,
    *,
    data: Mapping[str, JsonValue] | None = None,
) -> ExternalResponse:
    content = None
    restli_method = None
    if method == "GET":
        if data is not None or _READ_PATH.fullmatch(path) is None:
            raise ExternalRequestError("invalid_publication_request")
        if "?bq=" in path:
            restli_method = "BATCH_FINDER"
        elif "?ids=" in path:
            restli_method = "BATCH_GET"
        elif "?q=" in path or "&q=" in path:
            restli_method = "FINDER"
    elif method == "POST":
        if data is None or path not in _WRITE_PATHS:
            raise ExternalRequestError("invalid_publication_request")
        try:
            content = json.dumps(dict(data), ensure_ascii=False, separators=(",", ":")).encode()
        except (TypeError, ValueError, RecursionError):
            raise ExternalRequestError("invalid_publication_request") from None
        if len(content) > egress._MAX_PUBLICATION_BYTES:
            raise ExternalRequestError("invalid_publication_request")
    else:
        raise ExternalRequestError("invalid_publication_request")
    endpoint = egress._parse_endpoint(_API + path)
    return await _exchange(
        endpoint,
        method,
        token,
        content,
        "application/json" if content is not None else None,
        read_json=method == "GET" or path != "/rest/posts",
        restli_method=restli_method,
    )


async def linkedin_upload(
    url: str, token: SecretStr, content: bytes, media_type: str
) -> ExternalResponse:
    endpoint = egress._parse_endpoint(url)
    value = urlsplit(url)
    if (
        endpoint.origin != _UPLOAD
        or value.netloc != "www.linkedin.com"
        or _UPLOAD_PATH.fullmatch(value.path) is None
        or not value.query
        or not isinstance(content, bytes)
        or not 0 < len(content) <= MAX_IMAGE_BYTES
        or media_type not in IMAGE_MEDIA_TYPES.values()
    ):
        raise ExternalRequestError("invalid_publication_request")
    return await _exchange(endpoint, "PUT", token, content, media_type, read_json=False)
