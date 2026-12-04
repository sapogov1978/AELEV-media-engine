import json
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.inbound_adapters.viber.transport import (
    ViberSetupMethod,
    request_viber_setup,
)
from aelev_media_engine.security.credentials import (
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.security.egress import ExternalRequestError
from aelev_media_engine.security.models import Credential
from aelev_media_engine.source_adapters.contracts import https_url

VIBER_PROVIDER = "viber"


async def call_viber_setup(
    method: ViberSetupMethod, token: SecretStr, *, callback_url: str | None = None
) -> dict[str, object]:
    try:
        response = await request_viber_setup(method, token, callback_url=callback_url)
        result = json.loads(response.body) if response.status_code == 200 else None
    except (ExternalRequestError, ValueError):
        raise ValueError("Не удалось получить ответ Viber") from None
    if not isinstance(result, dict) or type(status := result.get("status")) is not int:
        raise ValueError("Viber вернул некорректный ответ")
    if status != 0:
        raise ValueError(f"Viber отклонил {method}. Код {status}.")
    return result


async def confirm_viber_channel(name: str, token: SecretStr) -> CredentialScope:
    result = await call_viber_setup("get_account_info", token)
    channel_id = result.get("Id") or result.get("id")
    channel_name = result.get("chat_hostname") or result.get("name")
    members = result.get("members")
    if (
        not isinstance(channel_id, str)
        or not channel_id
        or not isinstance(channel_name, str)
        or not channel_name
    ):
        raise ValueError("Viber не вернул сведения о канале")
    if not isinstance(members, list):
        raise ValueError("Viber не вернул список отправителей")
    if not any(
        isinstance(row, dict)
        and row.get("role") == "superadmin"
        and isinstance(row.get("id"), str)
        and row["id"]
        for row in members
    ):
        raise ValueError("Viber не подтвердил отправителя с ролью суперадминистратора")
    if channel_name.casefold() != name.strip().casefold():
        raise ValueError("Название канала Viber отличается от указанного")
    return CredentialScope.for_hashed_account(VIBER_PROVIDER, channel_id, "publish")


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
