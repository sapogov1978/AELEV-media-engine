import json
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_external_egress import Wire, response
from test_external_egress import wire as wire

from aelev_media_engine.adapters.mastodon import integration as mastodon
from aelev_media_engine.adapters.mastodon.publisher import MastodonAccount
from aelev_media_engine.adapters.telegram import integration as telegram
from aelev_media_engine.adapters.viber import integration as viber
from aelev_media_engine.adapters.viber.webhook import (
    resolve_viber_webhook_token,
    viber_channel_scope,
)
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.control_transport import ControlDeliveryRequest
from aelev_media_engine.security.credentials import CredentialVault
from aelev_media_engine.security.models import Actor, Credential

_ORIGIN = "https://mastodon.example"
_PROFILE = _ORIGIN + "/@description"
_ACCOUNT = {"id": "3020", "url": _PROFILE}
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


@pytest.mark.parametrize("declared", [False, True])
@pytest.mark.postgres
async def test_mastodon_checks_profile_and_id_before_retaining_secret(
    database_sessions: async_sessionmaker[AsyncSession],
    vault: CredentialVault,
    actor_id: UUID,
    wire: Wire,
    declared: bool,
) -> None:
    fields = {"token": _TOKEN}
    if declared:
        fields["account_id"] = SecretStr("3020")
    else:
        wire.responses.append(_json(_ACCOUNT))
    wire.responses.append(_json(_ACCOUNT))
    async with database_sessions.begin() as session:
        prepared = await mastodon.PUBLICATION_ACCOUNT_SETUP.prepare(
            session, vault, actor_id, _PROFILE, fields
        )
    paths = [bytes(stream.request).split(b" ", maxsplit=2)[1] for stream in wire.streams]
    assert paths == (
        [b"/api/v1/accounts/verify_credentials"]
        if declared
        else [b"/api/v1/accounts/lookup?acct=description", b"/api/v1/accounts/verify_credentials"]
    )
    authorization = f"Authorization: Bearer {_TOKEN.get_secret_value()}".lower().encode()
    assert authorization in wire.streams[-1].request.lower()
    if not declared:
        assert authorization not in wire.streams[0].request.lower()
    assert prepared.options == {"origin": _ORIGIN, "account_url": _PROFILE, "account_id": "3020"}
    account = MastodonAccount(prepared.credential_id, _ORIGIN, _PROFILE, "3020")
    async with database_sessions() as session:
        assert await vault.resolve(session, prepared.credential_id, account.scope) == _TOKEN


@pytest.mark.postgres
async def test_mastodon_rolls_back_secret_on_wrong_owner(
    database_sessions: async_sessionmaker[AsyncSession],
    vault: CredentialVault,
    actor_id: UUID,
    wire: Wire,
) -> None:
    wire.responses.extend([_json(_ACCOUNT), _json({**_ACCOUNT, "url": _ORIGIN + "/@different"})])
    async with database_sessions.begin() as session:
        with pytest.raises(ValueError, match="Mastodon не подтвердил токен"):
            await mastodon.PUBLICATION_ACCOUNT_SETUP.prepare(
                session, vault, actor_id, _PROFILE, {"token": _TOKEN}
            )
    async with database_sessions() as session:
        assert await session.scalar(select(Credential.id)) is None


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
