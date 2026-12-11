import asyncio
import base64
import gzip
from random import Random
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.whatsapp import transport
from aelev_media_engine.adapters.whatsapp.device import (
    read_device_channels,
    run_device,
    store_device,
)
from aelev_media_engine.adapters.whatsapp.transport import (
    Channel,
    RunRequest,
    RunResult,
    WhatsAppClientError,
)
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault
from aelev_media_engine.security.models import Actor, Credential

_CHANNEL = Channel(
    code="0029VbEFy5gIXnlrajvuE010", jid="120363000123456789@newsletter", name="Editorial Channel"
)
_SECOND_CODE = "0029VbEFy5gIXnlrajvuE011"
_SECOND_CHANNEL = "120363000123456799@newsletter"


def _snapshot(seed: int) -> SecretStr:
    compressed = gzip.compress(Random(seed).randbytes(72_000))
    return SecretStr(base64.b64encode(compressed).decode("ascii"))


async def _store(
    sessions: async_sessionmaker[AsyncSession], vault: CredentialVault, snapshot: SecretStr
) -> UUID:
    actor_id = uuid4()
    async with sessions.begin() as session:
        session.add(
            Actor(
                id=actor_id,
                login="test-editor",
                password_hash="test-password-hash",
                enabled=True,
                created_at=utc_now(),
            )
        )
        await session.flush()
        return await store_device(session, vault, snapshot, (_CHANNEL,), actor_id)


@pytest.mark.postgres
async def test_device_operations_use_latest_encrypted_snapshot_across_workers(
    database_sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = CredentialVault({"v1": b"1" * 32}, "v1")
    initial, updated, final = (_snapshot(seed) for seed in (1, 2, 3))
    device_ref = await _store(database_sessions, vault, initial)
    async with database_sessions() as session:
        credential = await session.scalar(select(Credential))
        assert credential is not None and credential.ciphertext is not None
        assert credential.id != device_ref
        assert len(credential.ciphertext) > 65_536
        assert initial.get_secret_value().encode() not in credential.ciphertext
        assert _CHANNEL.jid.encode() not in credential.ciphertext
        assert await read_device_channels(session, vault, device_ref) == (_CHANNEL,)
        with pytest.raises(CredentialUnavailable):
            await read_device_channels(session, vault, uuid4())

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_started = asyncio.Event()

    async def fake_run(snapshot: SecretStr, request: RunRequest) -> RunResult:
        if request.operation == "publish":
            assert snapshot == initial
            first_started.set()
            await release_first.wait()
            return RunResult(state="unknown", session=updated, reason="send_unconfirmed")
        second_started.set()
        assert snapshot == updated
        return RunResult(
            state="ready", session=final, channel_id=_SECOND_CHANNEL, name="Another Channel"
        )

    monkeypatch.setattr(transport, "run", fake_run)
    first = asyncio.create_task(
        run_device(
            database_sessions,
            vault,
            device_ref,
            RunRequest(
                "publish", _CHANNEL.code, channel_id=_CHANNEL.jid, attempt_id=uuid4(), text="Text"
            ),
        )
    )
    await asyncio.wait_for(first_started.wait(), timeout=5)
    second = asyncio.create_task(
        run_device(database_sessions, vault, device_ref, RunRequest("inspect", _SECOND_CODE))
    )
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(second_started.wait(), timeout=0.1)
    finally:
        release_first.set()
    publication, inspection = await asyncio.wait_for(asyncio.gather(first, second), timeout=5)
    assert publication.state == "unknown" and publication.session is None
    assert inspection.state == "ready" and inspection.session is None
    async with database_sessions() as session:
        channels = await read_device_channels(session, vault, device_ref)
        assert {channel.code for channel in channels} == {_CHANNEL.code, _SECOND_CODE}


@pytest.mark.postgres
async def test_device_refuses_to_send_to_a_different_channel(
    database_sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = CredentialVault({"v1": b"1" * 32}, "v1")
    device_ref = await _store(database_sessions, vault, _snapshot(1))

    async def fail_if_called(_snapshot: SecretStr, _request: RunRequest) -> RunResult:
        pytest.fail("The native client must not be started for an unbound channel.")

    monkeypatch.setattr(transport, "run", fail_if_called)
    with pytest.raises(WhatsAppClientError, match="^channel_mismatch$"):
        await run_device(
            database_sessions,
            vault,
            device_ref,
            RunRequest(
                "publish",
                _CHANNEL.code,
                channel_id=_SECOND_CHANNEL,
                attempt_id=uuid4(),
                text="Text",
            ),
        )
