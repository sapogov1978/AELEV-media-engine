import base64
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.security.credentials import (
    CredentialConfigurationError,
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.security.models import Credential, SecurityAudit

_NOW = datetime(2026, 12, 1, tzinfo=UTC)
_SCOPE = CredentialScope("example-platform", "configured-account", "publish")
_TOKEN = SecretStr("test-only-credential-value")
_REPLACEMENT = SecretStr("test-only-replacement-value")


@pytest.fixture
async def sessions(migrated_schema: Settings) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(migrated_schema)
    try:
        yield create_sessions(engine)
    finally:
        await engine.dispose()


def test_key_configuration_does_not_report_invalid_material(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad = "test-only-invalid-key-material"
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_KEYS_JSON", json.dumps({"v1": bad}))
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY", "v1")
    with pytest.raises(CredentialConfigurationError) as captured:
        CredentialVault.from_environment()
    assert bad not in str(captured.value)
    encoded = base64.b64encode(b"1" * 32).decode("ascii")
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_KEYS_JSON", json.dumps({"v1": encoded}))
    CredentialVault.from_environment()


@pytest.mark.postgres
async def test_credential_scope_expiry_rotation_and_revocation(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    old_vault = CredentialVault({"old": b"1" * 32}, "old")
    rotating_vault = CredentialVault({"old": b"1" * 32, "new": b"2" * 32}, "new")
    new_vault = CredentialVault({"new": b"2" * 32}, "new")
    expires_at = _NOW + timedelta(hours=1)
    async with sessions.begin() as session:
        key = await old_vault.store(session, _SCOPE, _TOKEN, expires_at=expires_at, now=_NOW)
    async with sessions() as session:
        row = await session.get(Credential, key)
        assert row is not None and row.ciphertext is not None and row.nonce is not None
        assert _TOKEN.get_secret_value().encode() not in row.ciphertext
        assert len(row.nonce) == 12
        assert await old_vault.resolve(session, key, _SCOPE, now=_NOW) == _TOKEN
        for other in (
            CredentialScope("other-platform", _SCOPE.account, _SCOPE.operation),
            CredentialScope(_SCOPE.provider, "other-account", _SCOPE.operation),
            CredentialScope(_SCOPE.provider, _SCOPE.account, "get_status"),
        ):
            with pytest.raises(CredentialUnavailable):
                await old_vault.resolve(session, key, other, now=_NOW)
        with pytest.raises(CredentialUnavailable):
            await old_vault.resolve(session, key, _SCOPE, now=expires_at)
        async with sessions.begin() as rotation:
            await rotating_vault.rotate(rotation, key, _SCOPE, now=_NOW)
        assert await new_vault.resolve(session, key, _SCOPE, now=_NOW) == _TOKEN
        with pytest.raises(CredentialUnavailable):
            await old_vault.resolve(session, key, _SCOPE, now=_NOW)
        async with sessions.begin() as replacement:
            await new_vault.rotate(
                replacement, key, _SCOPE, replacement=_REPLACEMENT, now=expires_at
            )
        assert await new_vault.resolve(session, key, _SCOPE, now=expires_at) == _REPLACEMENT
        async with sessions.begin() as revoke:
            await new_vault.revoke(revoke, key, _SCOPE, now=expires_at)
            await new_vault.revoke(revoke, key, _SCOPE, now=expires_at)
        with pytest.raises(CredentialUnavailable):
            await new_vault.resolve(session, key, _SCOPE, now=expires_at)
        await session.refresh(row)
        assert row.ciphertext is None and row.nonce is None
        actions = list(
            await session.scalars(
                select(SecurityAudit.action).where(SecurityAudit.subject_id == key)
            )
        )
        assert sorted(actions) == [
            "credential.revoked",
            "credential.rotated",
            "credential.rotated",
            "credential.stored",
        ]


@pytest.mark.postgres
async def test_credential_revision_prevents_reuse_after_token_changes(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    vault = CredentialVault({"v1": b"1" * 32}, "v1")
    async with sessions.begin() as session:
        key = await vault.store(session, _SCOPE, _TOKEN, now=_NOW)
    async with sessions() as session:
        version = await vault.revision(session, key, _SCOPE)
    async with sessions.begin() as session:
        await vault.rotate(session, key, _SCOPE, replacement=_REPLACEMENT, now=_NOW)
    async with sessions() as session:
        with pytest.raises(CredentialUnavailable):
            await vault.resolve(session, key, _SCOPE, expected_revision=version)
        newer = await vault.revision(session, key, _SCOPE)
        assert newer != version
        assert await vault.resolve(session, key, _SCOPE, expected_revision=newer) == _REPLACEMENT
    async with sessions.begin() as session:
        await vault.revoke(session, key, _SCOPE, now=_NOW)
    async with sessions() as session:
        with pytest.raises(CredentialUnavailable):
            await vault.revision(session, key, _SCOPE)


@pytest.mark.postgres
async def test_aes_gcm_binds_ciphertext_to_reference_and_scope(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    vault = CredentialVault({"v1": b"1" * 32}, "v1")
    altered_scope = CredentialScope(_SCOPE.provider, "other-account", _SCOPE.operation)
    async with sessions.begin() as session:
        original_id = await vault.store(session, _SCOPE, _TOKEN, now=_NOW)
        recipient_id = await vault.store(session, _SCOPE, _TOKEN, now=_NOW)
        original = await session.get(Credential, original_id)
        recipient = await session.get(Credential, recipient_id)
        assert original is not None and recipient is not None
        recipient.nonce = original.nonce
        recipient.ciphertext = original.ciphertext
        original.account = altered_scope.account
    async with sessions() as session:
        with pytest.raises(CredentialUnavailable):
            await vault.resolve(session, original_id, altered_scope, now=_NOW)
        with pytest.raises(CredentialUnavailable):
            await vault.resolve(session, recipient_id, _SCOPE, now=_NOW)
