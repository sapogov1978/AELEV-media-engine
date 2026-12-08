import re

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.account_fields import PublicationTextLimit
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
    if credential_ref.revision is None or not sender_id or not 0 < len(text) <= TEXT_LIMIT.maximum:
        raise ExternalRequestError("invalid_publication_request")

    async def resolve() -> SecretStr:
        async with credential_sessions() as session:
            return await egress._resolve_credential(scope, credential_ref, vault, session)

    return await request_secret_json(
        VIBER_CHANNEL_ORIGIN,
        "/pa/post",
        {"from": sender_id, "type": "text", "text": text},
        resolve,
        credential_field="auth_token",
        token_pattern=_VIBER_TOKEN,
    )
