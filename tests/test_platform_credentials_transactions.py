import json
from base64 import b64encode
from collections.abc import Mapping
from uuid import UUID

import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from test_editorial_api import editorial_client as editorial_client
from test_publication_targets import Sessions, _platform, _register
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.adapters.publication import (
    CredentialField,
    PreparedAccount,
    PublicationAccountSetup,
)
from aelev_media_engine.publication import registry
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.models import PublicationAccountBinding
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault
from aelev_media_engine.security.models import Credential

pytestmark = pytest.mark.postgres


async def test_failed_language_setup_rolls_back_entire_platform_update(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "AELEV_MEDIA_CREDENTIAL_KEYS_JSON",
        json.dumps({"test": b64encode(b"f" * 32).decode()}),
    )
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY", "test")
    token = "test-access-token-private"
    checked: list[str] = []

    async def prepare(
        session: AsyncSession,
        vault: CredentialVault,
        actor_id: UUID,
        url: str,
        fields: Mapping[str, SecretStr],
    ) -> PreparedAccount:
        checked.append(url)
        if len(checked) == 2:
            raise ValueError(fields["token"].get_secret_value())
        credential_id = await vault.store(
            session, CredentialScope("fixture", url, "publish"), fields["token"], actor_id=actor_id
        )
        return PreparedAccount(credential_id, {"url": url})

    setup = PublicationAccountSetup("fixture", (CredentialField("token", "Токен"),), prepare)
    monkeypatch.setattr(registry, "account_setups", lambda: {setup.key: setup})
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    payload = {**_platform("Площадка", "transaction"), "adapter": setup.key}
    before = await _register(client, payload)
    response = await client.put(
        f"/api/v1/channels/{before['id']}",
        headers=csrf(client),
        json={
            **payload,
            "name": "Новое имя",
            "expected_version": before["version"],
            "credentials": {"token": token},
        },
    )
    assert response.status_code == 422 and token not in response.text
    assert len(checked) == 2
    platforms = await client.get("/api/v1/channels")
    assert platforms.json() == [before]
    async with database_sessions() as session:
        for model in (Credential, PublicationAccountBinding, ControlRoute):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.parametrize("mode", ["shared", "separate"])
async def test_delete_revokes_only_the_removed_platform_credentials(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    monkeypatch.setenv(
        "AELEV_MEDIA_CREDENTIAL_KEYS_JSON",
        json.dumps({"test": b64encode(b"f" * 32).decode()}),
    )
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY", "test")

    async def prepare(
        session: AsyncSession,
        vault: CredentialVault,
        actor_id: UUID,
        url: str,
        fields: Mapping[str, SecretStr],
    ) -> PreparedAccount:
        ref = await vault.store(
            session, CredentialScope("fixture", url, "publish"), fields["token"], actor_id=actor_id
        )
        return PreparedAccount(ref, {"url": url})

    setup = PublicationAccountSetup("fixture", (CredentialField("token", "Токен"),), prepare)
    monkeypatch.setattr(registry, "account_setups", lambda: {setup.key: setup})
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    payload = _platform("Тест", "fixture")
    payload.update(adapter=setup.key, credential_mode=mode)
    if mode == "shared":
        payload["credentials"] = {"token": "shared-access"}
    else:
        for item in payload["destinations"]:
            item["credentials"] = {"token": item["language"] + "-access"}
    target = await _register(client, payload)
    async with database_sessions() as session:
        original = set(await session.scalars(select(Credential.id)))
    assert len(original) == (4 if mode == "shared" else 6)
    other = await _register(client, {**payload, "name": "Рабочая"})
    result = await client.delete(
        f"/api/v1/channels/{target['id']}?version={target['version']}", headers=csrf(client)
    )
    assert result.status_code == 204, result.text
    assert (await client.get("/api/v1/channels")).json() == [other]
    async with database_sessions() as session:
        revoked = list(
            await session.scalars(select(Credential).where(Credential.revoked_at.is_not(None)))
        )
        assert {c.id for c in revoked} == original
        assert all(c.nonce is None and c.ciphertext is None for c in revoked)
