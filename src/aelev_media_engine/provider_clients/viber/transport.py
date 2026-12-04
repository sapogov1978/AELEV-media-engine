import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Literal

import httpcore
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.security import egress
from aelev_media_engine.security.credentials import CredentialVault
from aelev_media_engine.security.egress import (
    CredentialReference,
    ExternalRequestError,
    ExternalResponse,
)

type ViberSetupMethod = Literal["get_account_info", "set_webhook"]

VIBER_CHANNEL_ORIGIN = "https://chatapi.viber.com"
_VIBER_TOKEN = re.compile(r"[A-Za-z0-9_+=/-]{20,512}")


async def request_viber_setup(
    method: ViberSetupMethod, token: SecretStr, *, callback_url: str | None = None
) -> ExternalResponse:
    """Выполнить настройку канала через фиксированный адрес Viber."""
    if method not in {"get_account_info", "set_webhook"} or (method == "set_webhook") != (
        callback_url is not None
    ):
        raise ExternalRequestError("invalid_publication_request")
    fields = {"url": callback_url} if callback_url is not None else {}
    return await _request_viber_channel(method, fields, token)


async def request_viber_control_post(
    credential_ref: CredentialReference,
    *,
    vault: CredentialVault,
    credential_sessions: async_sessionmaker[AsyncSession],
    sender_id: str,
    text: str,
) -> ExternalResponse:
    scope = credential_ref.scope
    if scope.provider != "viber" or scope.operation != "publish":
        raise ExternalRequestError("credential_scope")
    if credential_ref.origin != VIBER_CHANNEL_ORIGIN:
        raise ExternalRequestError("credential_origin")
    if credential_ref.revision is None or not sender_id or not 0 < len(text) <= 7000:
        raise ExternalRequestError("invalid_publication_request")

    async def resolve() -> SecretStr:
        async with credential_sessions() as session:
            return await egress._resolve_credential(scope, credential_ref, vault, session)

    return await _request_viber_channel(
        "post", {"from": sender_id, "type": "text", "text": text}, resolve
    )


async def _request_viber_channel(
    method: str,
    fields: Mapping[str, str],
    credential: SecretStr | Callable[[], Awaitable[SecretStr]],
) -> ExternalResponse:
    endpoint = egress._parse_endpoint(f"{VIBER_CHANNEL_ORIGIN}/pa/{method}")
    types = frozenset({"application/json"})
    log_context = egress._EXTERNAL_REQUEST.set(True)
    try:
        async with asyncio.timeout(10):
            addresses = await egress._addresses(endpoint)
            token = credential if isinstance(credential, SecretStr) else await credential()
            secret = token.get_secret_value()
            if not _VIBER_TOKEN.fullmatch(secret):
                raise ExternalRequestError("credential_unavailable")
            content = json.dumps({**fields, "auth_token": secret}, separators=(",", ":")).encode()
            if len(content) > egress._MAX_PUBLICATION_BYTES:
                raise ExternalRequestError("invalid_publication_request")
            headers = {
                **egress._request_headers(None, types),
                "host": endpoint.authority,
                "content-type": "application/json",
                "content-length": str(len(content)),
            }
            async with egress._pinned_exchange(
                endpoint,
                addresses,
                ssl_context=httpcore.default_ssl_context(),
                method="POST",
                url=endpoint.url,
                headers=headers,
                content=content,
                timeout_seconds=10,
            ) as response:
                if response.status in egress._REDIRECTS:
                    raise ExternalRequestError("too_many_redirects")
                result = await egress._read_response(response, endpoint, types, 131_072)
                if secret.encode("ascii") in result.body:
                    raise ExternalRequestError("unsupported_response")
                return ExternalResponse(
                    result.status_code, result.content_type, {}, result.body, result.url
                )
    except (TimeoutError, httpcore.TimeoutException):
        raise ExternalRequestError("timeout") from None
    except (httpcore.NetworkError, httpcore.ProtocolError, OSError, ValueError):
        raise ExternalRequestError("network_failed") from None
    finally:
        egress._EXTERNAL_REQUEST.reset(log_context)
