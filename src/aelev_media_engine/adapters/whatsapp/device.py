from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.security.credentials import (
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.security.models import Credential

from . import transport
from .transport import Channel, RunRequest, RunResult, WhatsAppClientError

_DEVICE_BYTES = 2 * 1024 * 1024


class _Device(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    snapshot: str = Field(repr=False)
    channels: tuple[Channel, ...] = Field(min_length=1)

    @field_validator("channels")
    @classmethod
    def check_codes(cls, channels: tuple[Channel, ...]) -> tuple[Channel, ...]:
        if len({channel.code for channel in channels}) != len(channels):
            raise ValueError("Повторяются коды канала")
        return channels

    def seal(self) -> SecretStr:
        return SecretStr(self.model_dump_json())


def _scope(device_ref: UUID) -> CredentialScope:
    return CredentialScope.for_hashed_account("whatsapp", str(device_ref), "device_session")


async def store_device(
    session: AsyncSession,
    vault: CredentialVault,
    snapshot: SecretStr,
    channels: tuple[Channel, ...],
    actor_id: UUID,
) -> UUID:
    try:
        transport._snapshot_value(snapshot)
        device = _Device(snapshot=snapshot.get_secret_value(), channels=channels)
    except ValueError:
        raise WhatsAppClientError("invalid_session") from None
    device_ref = uuid4()
    await vault.store(
        session,
        _scope(device_ref),
        device.seal(),
        actor_id=actor_id,
        max_value_bytes=_DEVICE_BYTES,
    )
    return device_ref


async def _read_device(
    session: AsyncSession,
    vault: CredentialVault,
    scope: CredentialScope,
    *,
    lock: bool = False,
) -> tuple[UUID, _Device]:
    query = select(Credential.id).where(
        Credential.provider == scope.provider,
        Credential.account == scope.account,
        Credential.operation == scope.operation,
        Credential.revoked_at.is_(None),
    )
    if lock:
        query = query.with_for_update()
    ids = (await session.scalars(query)).all()
    if len(ids) != 1:
        raise CredentialUnavailable()
    value = await vault.resolve(session, ids[0], scope)
    try:
        return ids[0], _Device.model_validate_json(value.get_secret_value())
    except ValidationError:
        raise CredentialUnavailable() from None


async def read_device_channels(
    session: AsyncSession, vault: CredentialVault, device_ref: UUID
) -> tuple[Channel, ...]:
    _, device = await _read_device(session, vault, _scope(device_ref))
    return device.channels


async def run_device_locked(
    session: AsyncSession,
    vault: CredentialVault,
    device_ref: UUID,
    payload: RunRequest,
) -> RunResult:
    scope = _scope(device_ref)
    credential_id, device = await _read_device(session, vault, scope, lock=True)
    channels = {channel.code: channel for channel in device.channels}
    bound = channels.get(payload.code)
    if payload.operation != "inspect" and (bound is None or bound.jid != payload.channel_id):
        raise WhatsAppClientError("channel_mismatch")
    result = await transport.run(SecretStr(device.snapshot), payload)

    if payload.operation == "inspect" and result.state == "ready":
        channel_id, name = result.channel_id, result.name
        assert channel_id is not None and name is not None
        if bound is not None and bound.jid != channel_id:
            result = RunResult(state="refused", reason="channel_mismatch", session=result.session)
        else:
            channels[payload.code] = Channel(code=payload.code, jid=channel_id, name=name)

    latest = result.session.get_secret_value() if result.session is not None else device.snapshot
    updated = _Device(snapshot=latest, channels=tuple(channels.values()))
    if updated != device:
        await vault.rotate(
            session,
            credential_id,
            scope,
            replacement=updated.seal(),
            max_value_bytes=_DEVICE_BYTES,
        )
    return result.model_copy(update={"session": None})


async def run_device(
    sessions: async_sessionmaker[AsyncSession],
    vault: CredentialVault,
    device_ref: UUID,
    payload: RunRequest,
) -> RunResult:
    async with sessions.begin() as session:
        return await run_device_locked(session, vault, device_ref, payload)
