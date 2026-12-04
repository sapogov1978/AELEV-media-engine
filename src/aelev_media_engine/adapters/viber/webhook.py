import hmac
import json
from dataclasses import dataclass, field
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.adapters.viber.transport import ViberSetupMethod, request_viber_setup
from aelev_media_engine.security.credentials import (
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.security.egress import ExternalRequestError
from aelev_media_engine.security.models import Credential
from aelev_media_engine.source_adapters.contracts import https_url

VIBER_PROVIDER = "viber"


@dataclass(frozen=True, slots=True)
class ViberChannel:
    id: str
    name: str
    sender_ids: tuple[str, ...] = field(repr=False)

    @property
    def scope(self) -> CredentialScope:
        return viber_channel_scope(self.id)


def viber_channel_scope(channel_id: str) -> CredentialScope:
    identifier = sha256(channel_id.encode()).hexdigest()
    return CredentialScope(VIBER_PROVIDER, f"v1:{identifier}", "publish")


async def _call_viber_setup(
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


async def discover_viber_channel(token: SecretStr) -> ViberChannel:
    result = await _call_viber_setup("get_account_info", token)
    channel_id = result.get("Id") or result.get("id")
    name = result.get("chat_hostname") or result.get("name")
    members = result.get("members")
    if not isinstance(channel_id, str) or not channel_id or not isinstance(name, str) or not name:
        raise ValueError("Viber не вернул сведения о канале")
    if not isinstance(members, list):
        raise ValueError("Viber не вернул список отправителей")
    sender_ids = tuple(
        dict.fromkeys(
            row["id"]
            for row in members
            if isinstance(row, dict)
            and row.get("role") == "superadmin"
            and isinstance(row.get("id"), str)
            and row["id"]
        )
    )
    if not sender_ids:
        raise ValueError("Viber не подтвердил отправителя с ролью суперадминистратора")
    return ViberChannel(channel_id, name, sender_ids)


def viber_callback_origin(origin: str) -> str:
    address = urlsplit(https_url(origin))
    if address.path not in {"", "/"} or address.query or address.fragment:
        raise ValueError("Укажите основной HTTPS-адрес Media Engine")
    return f"{address.scheme}://{address.netloc}"


async def register_viber_webhook(token: SecretStr, credential_id: UUID, *, origin: str) -> None:
    callback_url = f"{viber_callback_origin(origin)}/webhooks/viber/{credential_id}"
    await _call_viber_setup("set_webhook", token, callback_url=callback_url)


async def store_viber_credential(
    session: AsyncSession,
    vault: CredentialVault,
    channel: ViberChannel,
    token: SecretStr,
    *,
    actor_id: UUID,
) -> UUID:
    scope = channel.scope
    lock = int.from_bytes(
        sha256(f"viber:webhook:{scope.account}".encode()).digest()[:8], signed=True
    )
    await session.execute(select(func.pg_advisory_xact_lock(lock)))
    existing_ids = await session.scalars(
        select(Credential.id).where(
            Credential.provider == scope.provider,
            Credential.account == scope.account,
            Credential.operation == scope.operation,
            Credential.revoked_at.is_(None),
        )
    )
    for credential_id in existing_ids:
        try:
            existing = await vault.resolve(session, credential_id, scope)
        except CredentialUnavailable:
            continue
        if hmac.compare_digest(
            existing.get_secret_value().encode(), token.get_secret_value().encode()
        ):
            return credential_id
    return await vault.store(session, scope, token, actor_id=actor_id)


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
