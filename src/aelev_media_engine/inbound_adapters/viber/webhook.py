from urllib.parse import urlsplit
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.provider_clients.viber.channel import VIBER_PROVIDER, call_viber_setup
from aelev_media_engine.security.credentials import (
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.security.models import Credential
from aelev_media_engine.source_adapters.contracts import https_url


def viber_callback_origin(origin: str) -> str:
    address = urlsplit(https_url(origin))
    if address.path not in {"", "/"} or address.query or address.fragment:
        raise ValueError("Укажите основной HTTPS-адрес Media Engine")
    return f"{address.scheme}://{address.netloc}"


async def register_viber_webhook(token: SecretStr, credential_id: UUID, *, origin: str) -> None:
    callback_url = f"{viber_callback_origin(origin)}/webhooks/viber/{credential_id}"
    await call_viber_setup("set_webhook", token, callback_url=callback_url)


async def resolve_viber_webhook_token(session: AsyncSession, credential_id: UUID) -> SecretStr:
    account = await session.scalar(
        select(Credential.account).where(
            Credential.id == credential_id,
            Credential.provider == VIBER_PROVIDER,
            Credential.operation == "publish",
            Credential.revoked_at.is_(None),
        )
    )
    if account is None:
        raise CredentialUnavailable()
    vault = CredentialVault.from_environment()
    return await vault.resolve(
        session, credential_id, CredentialScope(VIBER_PROVIDER, account, "publish")
    )
