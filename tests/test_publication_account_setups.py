import json
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_external_egress import Wire, response
from test_external_egress import wire as wire

from aelev_media_engine.adapters.telegram import integration as telegram
from aelev_media_engine.adapters.viber import integration as viber
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.inbound_adapters.viber.webhook import resolve_viber_webhook_token
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.provider_clients.viber.channel import viber_channel_scope
from aelev_media_engine.publication.control_transport import ControlDeliveryRequest
from aelev_media_engine.security.credentials import CredentialVault
from aelev_media_engine.security.models import Actor, Credential

_VIBER_CHANNEL_URL = "https://invite.viber.com/?g2=TestInvite%2F%2B0123"
_VIBER_CHANNEL_ID = "pa:1011"
_TOKEN = SecretStr("publication-account-test-token")


@pytest.fixture
def vault() -> CredentialVault:
    return CredentialVault({"test": b"x" * 32}, "test")


@pytest.fixture
async def actor_id(database_sessions: async_sessionmaker[AsyncSession]) -> UUID:
    actor_id = uuid4()
    async with database_sessions.begin() as session:
        session.add(
            Actor(
                id=actor_id,
                login="publications-editor",
                password_hash="fixture",
                enabled=True,
                created_at=utc_now(),
            )
        )
    return actor_id


def _json(value: object) -> bytes:
    return response(200, json.dumps(value).encode(), b"Content-Type: application/json")


@pytest.mark.postgres
async def test_viber_checks_channel_saves_secret_and_leaves_webhook_to_trusted_setup(
    database_sessions: async_sessionmaker[AsyncSession],
    vault: CredentialVault,
    actor_id: UUID,
    wire: Wire,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _json(
        {
            "status": 0,
            "id": _VIBER_CHANNEL_ID,
            "name": "Test Viber",
            "members": [{"id": "sender-fixture", "role": "superadmin"}],
        }
    )
    wire.responses.extend([account, account, account])
    scope = viber_channel_scope(_VIBER_CHANNEL_ID)
    monkeypatch.setattr(CredentialVault, "from_environment", lambda: vault)
    async with database_sessions.begin() as session:
        webhook_id = await vault.store(session, scope, _TOKEN, actor_id=actor_id)
        with pytest.raises(ValueError, match="Название канала Viber отличается"):
            await viber.PUBLICATION_ACCOUNT_SETUP.prepare(
                session,
                vault,
                actor_id,
                _VIBER_CHANNEL_URL,
                {"token": _TOKEN, "channel_name": SecretStr("Wrong Name")},
            )
        fields = {"token": _TOKEN, "channel_name": SecretStr("Test Viber")}
        prepared = [
            await viber.PUBLICATION_ACCOUNT_SETUP.prepare(
                session, vault, actor_id, _VIBER_CHANNEL_URL, fields
            )
            for _ in range(2)
        ]
    assert all(
        item.options == {"channel_id": _VIBER_CHANNEL_ID, "channel_url": _VIBER_CHANNEL_URL}
        for item in prepared
    )
    assert all(
        stream.request.startswith(b"POST /pa/get_account_info HTTP/1.1") for stream in wire.streams
    )
    monkeypatch.delenv("AELEV_MEDIA_ADAPTER_CONFIG_DIR", raising=False)
    monkeypatch.delenv("AELEV_MEDIA_VIBER_CHANNELS_JSON", raising=False)
    integration = viber.load_publication(
        database_sessions,
        image_storage=None,
        stored_accounts=tuple(
            {**item.options, "credential_id": str(item.credential_id)} for item in prepared
        ),
    )
    assert integration is not None and integration.control is not None
    for item in prepared:
        request = ControlDeliveryRequest(
            uuid4(), uuid4(), _VIBER_CHANNEL_URL, Language.RU, str(item.credential_id), None, "Test"
        )
        assert integration.control.permits_target(request)
    async with database_sessions() as session:
        ids = {item.credential_id for item in prepared}
        assert len(ids | {webhook_id}) == 3
        assert set(await session.scalars(select(Credential.id))) == ids | {webhook_id}
        for credential_id in ids:
            assert await vault.resolve(session, credential_id, scope) == _TOKEN
        assert await resolve_viber_webhook_token(session, webhook_id) == _TOKEN


def test_telegram_runtime_keeps_legacy_and_replacement_accounts_for_same_channel(
    vault: CredentialVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AELEV_MEDIA_ADAPTER_CONFIG_DIR", raising=False)
    monkeypatch.setattr(CredentialVault, "from_environment", lambda: vault)
    previous_id, replacement_id = str(uuid4()), str(uuid4())
    channel: dict[str, JsonValue] = {"channel_url": "https://t.me/aelev", "chat_id": -123}
    previous = {**channel, "credential_id": previous_id}
    monkeypatch.setenv("AELEV_MEDIA_TELEGRAM_CHANNELS_JSON", json.dumps([previous]))
    integration = telegram.load_publication(
        async_sessionmaker(),
        image_storage=None,
        stored_accounts=(previous, {**channel, "credential_id": replacement_id}),
    )
    assert integration is not None and integration.control is not None
    for credential_id in (previous_id, replacement_id):
        assert integration.control.permits_target(
            ControlDeliveryRequest(
                uuid4(), uuid4(), "https://t.me/aelev", Language.RU, credential_id, None, "Test"
            )
        )
        assert not integration.control.permits_target(
            ControlDeliveryRequest(
                uuid4(), uuid4(), "https://t.me/other", Language.EN, credential_id, None, "Other"
            )
        )
