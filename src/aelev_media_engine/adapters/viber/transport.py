import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.account_fields import PublicationTextLimit
from aelev_media_engine.runtime_environment import runtime_environment
from aelev_media_engine.security import egress
from aelev_media_engine.security.credentials import CredentialVault
from aelev_media_engine.security.egress import (
    CredentialReference,
    ExternalRequestError,
    ExternalResponse,
    request_secret_json,
)

VIBER_CHANNEL_ORIGIN = "https://chatapi.viber.com"
TEXT_LIMIT = PublicationTextLimit("text", 7000, "code_points")
CAPTION_LIMIT = PublicationTextLimit("caption", 768, "code_points")
_VIBER_TOKEN = re.compile(r"[A-Za-z0-9_+=/-]{20,512}")


async def request_viber_channel_info(token: SecretStr) -> ExternalResponse:
    return await request_secret_json(
        VIBER_CHANNEL_ORIGIN,
        "/pa/get_account_info",
        {},
        token,
        credential_field="auth_token",
        token_pattern=_VIBER_TOKEN,
    )


async def _channel_request(
    credential_ref: CredentialReference,
    path: Literal["/pa/post", "/pa/set_webhook"],
    fields: dict[str, str],
    *,
    vault: CredentialVault,
    credential_sessions: async_sessionmaker[AsyncSession],
) -> ExternalResponse:
    scope = credential_ref.scope
    if scope.provider != "viber" or scope.operation != "publish":
        raise ExternalRequestError("credential_scope")
    if credential_ref.origin != VIBER_CHANNEL_ORIGIN:
        raise ExternalRequestError("credential_origin")
    if credential_ref.revision is None:
        raise ExternalRequestError("invalid_publication_request")

    async def resolve() -> SecretStr:
        async with credential_sessions() as session:
            return await egress._resolve_credential(scope, credential_ref, vault, session)

    return await request_secret_json(
        VIBER_CHANNEL_ORIGIN,
        path,
        fields,
        resolve,
        credential_field="auth_token",
        token_pattern=_VIBER_TOKEN,
    )


async def request_viber_post(
    credential_ref: CredentialReference,
    *,
    vault: CredentialVault,
    credential_sessions: async_sessionmaker[AsyncSession],
    sender_id: str,
    text: str,
    media: str | None = None,
) -> ExternalResponse:
    limit = TEXT_LIMIT if media is None else CAPTION_LIMIT
    if not sender_id or not 0 < len(text) <= limit.maximum:
        raise ExternalRequestError("invalid_publication_request")
    fields = {"from": sender_id, "type": "text", "text": text}
    if media is not None:
        url = urlsplit(media)
        if url.scheme != "https" or not url.hostname or not url.path.endswith(".jpeg"):
            raise ExternalRequestError("invalid_publication_request")
        fields.update(type="picture", media=media)
    return await _channel_request(
        credential_ref,
        "/pa/post",
        fields,
        vault=vault,
        credential_sessions=credential_sessions,
    )


async def request_viber_webhook(
    credential_ref: CredentialReference,
    *,
    vault: CredentialVault,
    credential_sessions: async_sessionmaker[AsyncSession],
) -> ExternalResponse:
    env = runtime_environment()
    origin = env.get("AELEV_MEDIA_PUBLIC_URL") or env.get("RENDER_EXTERNAL_URL") or ""
    endpoint = egress._parse_endpoint(origin, origin_only=True)
    if endpoint.port != 443:
        raise ExternalRequestError("invalid_url")
    return await _channel_request(
        credential_ref,
        "/pa/set_webhook",
        {"url": f"{endpoint.origin}/webhooks/viber/{credential_ref.id}"},
        vault=vault,
        credential_sessions=credential_sessions,
    )
