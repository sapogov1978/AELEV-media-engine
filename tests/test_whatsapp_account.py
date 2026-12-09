import json
from uuid import UUID

import pytest
from pydantic import SecretStr, TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_external_egress import Wire, response
from test_external_egress import wire as wire
from test_publication_account_setups import actor_id as actor_id
from test_publication_account_setups import vault as vault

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
from aelev_media_engine.security.models import Credential

_CODE = "AbCdEfGhIjKlMnOpQrStUvWx"
_OTHER_CODE = "Z" * 24
_ID = "120363000000000001@newsletter"
_OTHER_ID = "120363000000000002@newsletter"
_URL = f"https://whatsapp.com/channel/{_CODE}"
_TOKEN = SecretStr("fixture-whapi-device")


def _channel(**changes: object) -> bytes:
    data = {"id": _ID, "invite_code": _CODE, "role": "admin", "type": "newsletter", **changes}
    return response(200, json.dumps(data).encode(), b"Content-Type: application/json")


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
async def test_shared_token_is_bound_to_each_verified_channel(
    database_sessions: async_sessionmaker[AsyncSession],
    vault: CredentialVault,
    actor_id: UUID,
    wire: Wire,
) -> None:
    wire.responses.extend(
        [_channel(), _channel(role="owner", invite_code=_OTHER_CODE, id=_OTHER_ID)]
    )
    accounts = []
    for code in (_CODE, _OTHER_CODE):
        async with database_sessions.begin() as session:
            prepared = await prepare_account(
                session, vault, actor_id, f"https://whatsapp.com/channel/{code}", {"token": _TOKEN}
            )
            assert set(prepared.options) == {"newsletter_id", "destination_url"}
            account = TypeAdapter(WhatsAppAccount).validate_python(
                {**prepared.options, "credential_id": prepared.credential_id}
            )
            record = await session.get_one(Credential, account.credential_id)
            assert _TOKEN.get_secret_value().encode() not in record.ciphertext
            assert await vault.resolve(session, account.credential_id, account.scope) == _TOKEN
            accounts.append(account)
    first, second = accounts
    assert first.scope != second.scope and first.credential_id != second.credential_id
    assert [stream.request.split(b" HTTP/", 1)[0] for stream in wire.streams] == [
        f"GET /newsletters/link/{code}".encode() for code in (_CODE, _OTHER_CODE)
    ]
    assert all(stream.tls_hostname == "gate.whapi.cloud" for stream in wire.streams)
    async with database_sessions() as session:
        with pytest.raises(CredentialUnavailable):
            await vault.resolve(session, first.credential_id, second.scope)

    wire.responses.extend(
        [
            _channel(subscribers_count=0, invite_code=None),
            _channel(),
            _channel(subscribers_count=True),
            _channel(id=_OTHER_ID, subscribers_count=27),
        ]
    )
    assert await subscribers(database_sessions, vault, first) == 0
    assert await subscribers(database_sessions, vault, first) is None
    assert await subscribers(database_sessions, vault, first) is None
    assert await subscribers(database_sessions, vault, first) is None
    assert all(
        stream.request.startswith(f"GET /newsletters/link/{_CODE} HTTP/1.1".encode())
        for stream in wire.streams[2:]
    )


@pytest.mark.postgres
async def test_rejected_channels_leave_no_credentials(
    database_sessions: async_sessionmaker[AsyncSession],
    vault: CredentialVault,
    actor_id: UUID,
    wire: Wire,
) -> None:
    async with database_sessions.begin() as session:
        for reply, error in (
            (_channel(role="subscriber"), InvalidPlatformAccount),
            (_channel(role="guest"), InvalidPlatformAccount),
            (_channel(role=None), InvalidPlatformAccount),
            (_channel(invite_code=_OTHER_CODE), InvalidPlatformAccount),
            (_channel(id="1234567890@s.whatsapp.net"), PlatformAccountUnavailable),
            (_channel(type="group"), PlatformAccountUnavailable),
            (response(401, b"{}", b"Content-Type: application/json"), InvalidPlatformAccount),
            (response(429, b"{}", b"Content-Type: application/json"), PlatformAccountUnavailable),
        ):
            wire.responses.append(reply)
            with pytest.raises(error):
                await prepare_account(session, vault, actor_id, _URL, {"token": _TOKEN})
        assert not (await session.scalars(select(Credential.id))).all()
