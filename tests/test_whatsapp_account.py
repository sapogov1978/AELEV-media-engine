import json
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr, TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_publication_account_setups import actor_id as actor_id
from test_publication_account_setups import vault as vault

from aelev_media_engine.adapters.whatsapp import transport
from aelev_media_engine.adapters.whatsapp.account import (
    WhatsAppAccount,
    normalize_destination,
    prepare_account,
    subscribers,
)
from aelev_media_engine.publication.registry import (
    InvalidPlatformAccount,
    PlatformAccountUnavailable,
)
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault
from aelev_media_engine.security.egress import ExternalResponse
from aelev_media_engine.security.models import Credential

_CODE = "AbCdEfGhIjKlMnOpQrStUvWx"
_OTHER = "Z" * 24
_URL = f"https://whatsapp.com/channel/{_CODE}"


def channel(code: str = _CODE, **kwargs: object) -> dict[str, object]:
    return {
        "id": code,
        "url": "https://whatsapp.com/channel/" + code,
        "name": "Новости",
        "can_publish": True,
        **kwargs,
    }


def reply(data: object, status: int = 200) -> ExternalResponse:
    return ExternalResponse(
        status, "application/json", {}, json.dumps(data).encode(), "http://whatsapp-web"
    )


def test_recognizes_only_channel_invite_urls() -> None:
    assert normalize_destination(_URL) == _URL
    assert normalize_destination(f"https://www.whatsapp.com/channel/{_CODE}/") == _URL
    for url in (
        f"https://chat.whatsapp.com/{_CODE}",
        "https://wa.me/12345678901",
        f"https://whatsapp.com.evil.test/channel/{_CODE}",
        f"https://whatsapp.com@evil.test/channel/{_CODE}",
        _URL + "/123",
        _URL[:-1],
        _URL + "?token=test",
        _URL + "#fragment",
        _URL.replace("https:", "http:"),
    ):
        assert normalize_destination(url) is None


@pytest.mark.postgres
async def test_profile_bound_to_each_verified_channel(
    database_sessions: async_sessionmaker[AsyncSession],
    vault: CredentialVault,
    actor_id: UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = SecretStr(str(uuid4()))
    request = AsyncMock(
        side_effect=[
            reply({"channels": [channel()]}),
            reply({"channels": [channel(_OTHER)]}),
            reply({"channels": [channel(subscribers=0)]}),
            reply({"channels": [channel()]}),
            reply({"channels": [channel(_OTHER, subscribers=2)]}),
        ]
    )
    monkeypatch.setattr(transport, "request", request)
    accounts = []
    for code in (_CODE, _OTHER):
        async with database_sessions.begin() as session:
            prepared = await prepare_account(
                session,
                vault,
                actor_id,
                f"https://whatsapp.com/channel/{code}",
                {"session_id": profile},
            )
            account = TypeAdapter(WhatsAppAccount).validate_python(
                {**prepared.options, "credential_id": prepared.credential_id}
            )
            record = await session.get_one(Credential, account.credential_id)
            assert profile.get_secret_value().encode() not in record.ciphertext
            assert await vault.resolve(session, account.credential_id, account.scope) == profile
            accounts.append(account)
    first, second = accounts
    async with database_sessions() as session:
        with pytest.raises(CredentialUnavailable):
            await vault.resolve(session, first.credential_id, second.scope)
    assert await subscribers(database_sessions, vault, first) == 0
    assert await subscribers(database_sessions, vault, first) is None
    assert await subscribers(database_sessions, vault, first) is None


@pytest.mark.postgres
async def test_rejected_channels_leave_no_credentials(
    database_sessions: async_sessionmaker[AsyncSession],
    vault: CredentialVault,
    actor_id: UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = SecretStr(str(uuid4()))
    async with database_sessions.begin() as session:
        for candidate, error in [
            (channel(can_publish=False), InvalidPlatformAccount),
            (channel(_OTHER), InvalidPlatformAccount),
            (channel(id=_OTHER), InvalidPlatformAccount),
            (channel(subscribers=True), PlatformAccountUnavailable),
        ]:
            monkeypatch.setattr(
                transport, "request", AsyncMock(return_value=reply({"channels": [candidate]}))
            )
            with pytest.raises(error):
                await prepare_account(session, vault, actor_id, _URL, {"session_id": profile})
        with pytest.raises(InvalidPlatformAccount):
            await prepare_account(session, vault, actor_id, _URL, {"token": SecretStr("old")})
        assert not (await session.scalars(select(Credential.id))).all()
