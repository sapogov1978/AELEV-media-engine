import asyncio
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

from aelev_media_engine.adapters.x.account import (
    XAccount,
    access_reference,
    authenticated_user,
    normalize_destination,
    prepare_account,
)
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault
from aelev_media_engine.security.egress import ExternalRequestError
from aelev_media_engine.security.models import Credential

_FIELDS = {
    "access_token": SecretStr("fixture-user-access"),
    "client_id": SecretStr("fixture-client"),
    "refresh_token": SecretStr("fixture-grant"),
}


def _reply(payload: object, status: int = 200) -> bytes:
    return response(status, json.dumps(payload).encode(), b"Content-Type: application/json")


def _identity(user_id: str = "81", username: str = "Demo") -> bytes:
    return _reply({"data": {"id": user_id, "username": username}})


def _refresh(access: str = "new-access", refresh: str = "new-refresh") -> bytes:
    return _reply(
        {
            "access_token": access,
            "refresh_token": refresh,
            "expires_in": 7200,
            "token_type": "bearer",
            "scope": "users.read tweet.read tweet.write media.write offline.access",
        }
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://x.com/DeMo",
        "https://www.twitter.com/demo/",
        "https://x.com/Demo?s=21&t=shared",
    ],
)
def test_canonical_profile(url: str) -> None:
    assert normalize_destination(url) == "https://x.com/demo"


@pytest.mark.parametrize(
    "url",
    [
        "https://x.com/intent",
        "https://x.com/i",
        "https://x.com/demo/status/123",
        "https://twitter.com@other.test/demo",
        "https://other.test/x.com/demo",
        "http://x.com/demo",
        "https://x.com/foo?bar",
        "https://x.com/demó",
        "https://x.com/extra_long_handle",
    ],
)
def test_reject_non_profile_url(url: str) -> None:
    assert normalize_destination(url) is None


async def test_setup_reads_only_current_owner_and_refuses_redirect(wire: Wire) -> None:
    wire.responses.extend([_identity(), response(302, b"", b"Location: https://other.test/token")])
    assert await authenticated_user(_FIELDS["access_token"]) == ("81", "demo")
    with pytest.raises(ExternalRequestError):
        await authenticated_user(_FIELDS["access_token"])
    assert len(wire.streams) == 2
    for stream in wire.streams:
        assert stream.request.startswith(b"GET /2/users/me HTTP/1.1")
        assert stream.tls_hostname == "api.x.com"
        assert b"Bearer fixture-user-access" in stream.request


@pytest.mark.postgres
async def test_language_bindings_share_rotating_grant_and_recheck_their_own_credential(
    database_sessions: async_sessionmaker[AsyncSession],
    vault: CredentialVault,
    actor_id: UUID,
    wire: Wire,
) -> None:
    wire.responses.extend([_identity(), _refresh(), _identity()])
    profile = "https://x.com/demo"

    async def bind() -> XAccount:
        async with database_sessions.begin() as session:
            prepared = await prepare_account(session, vault, actor_id, profile, _FIELDS)
            return TypeAdapter(XAccount).validate_python(
                {**prepared.options, "credential_id": prepared.credential_id}
            )

    first, second = await asyncio.gather(bind(), bind())
    assert first.grant_id == second.grant_id and first.credential_id != second.credential_id
    refs = await asyncio.gather(
        access_reference(first, vault, database_sessions),
        access_reference(second, vault, database_sessions),
    )
    later = await bind()
    assert later.grant_id == first.grant_id
    await access_reference(later, vault, database_sessions)
    # The initial access token and the original rotating token were accepted from the saved form.
    assert [r.request.split(b" HTTP/1.1", 1)[0] for r in wire.streams] == [
        b"GET /2/users/me",
        b"POST /2/oauth2/token",
        b"GET /2/users/me",
    ]
    assert b"refresh_token=fixture-grant" in wire.streams[1].request
    assert b"client_id=fixture-client" in wire.streams[1].request
    async with database_sessions.begin() as session:
        for ref in refs:
            assert await vault.resolve(
                session, ref.id, ref.scope, expected_revision=ref.revision
            ) == SecretStr("new-access")
        grant_record = await session.scalar(
            select(Credential).where(Credential.id == first.grant_id)
        )
        assert (
            grant_record
            and grant_record.ciphertext
            and b"new-refresh" not in grant_record.ciphertext
        )
        await vault.revoke(session, first.credential_id, first.scope, actor_id=actor_id)
    with pytest.raises(CredentialUnavailable):
        await access_reference(first, vault, database_sessions)
    assert (await access_reference(second, vault, database_sessions)).id == second.credential_id


@pytest.mark.postgres
async def test_refresh_token_from_another_user_never_reaches_transport(
    database_sessions: async_sessionmaker[AsyncSession],
    vault: CredentialVault,
    actor_id: UUID,
    wire: Wire,
) -> None:
    wire.responses.extend(
        [_identity(), _refresh(), _identity("82", "Other"), _identity("82", "Other")]
    )
    async with database_sessions.begin() as session:
        prepared = await prepare_account(session, vault, actor_id, "https://x.com/demo", _FIELDS)
    bound = TypeAdapter(XAccount).validate_python(
        {**prepared.options, "credential_id": prepared.credential_id}
    )
    for _ in range(2):
        with pytest.raises(CredentialUnavailable):
            await access_reference(bound, vault, database_sessions)
    assert sum(s.request.startswith(b"POST /2/oauth2/token ") for s in wire.streams) == 1
    async with database_sessions() as session:
        assert (
            await vault.resolve(session, bound.credential_id, bound.scope)
            == _FIELDS["access_token"]
        )


@pytest.mark.postgres
async def test_replacement_access_must_match_existing_grant(
    database_sessions: async_sessionmaker[AsyncSession],
    vault: CredentialVault,
    actor_id: UUID,
    wire: Wire,
) -> None:
    wire.responses.extend([_identity(), _identity("83", "new_owner")])
    async with database_sessions.begin() as session:
        await prepare_account(session, vault, actor_id, "https://x.com/demo", _FIELDS)
    async with database_sessions.begin() as session:
        with pytest.raises(ValueError, match="другому профилю"):
            await prepare_account(
                session,
                vault,
                actor_id,
                "https://x.com/demo",
                {**_FIELDS, "access_token": SecretStr("another-access")},
            )


@pytest.mark.postgres
async def test_confidential_client_refresh_preserves_text_access_when_media_scope_is_missing(
    database_sessions: async_sessionmaker[AsyncSession],
    vault: CredentialVault,
    actor_id: UUID,
    wire: Wire,
) -> None:
    wire.responses.extend(
        [
            _identity(),
            _reply(
                {
                    "access_token": "current",
                    "refresh_token": "successor",
                    "token_type": "bearer",
                    "expires_in": 7200,
                    "scope": "users.read tweet.read tweet.write offline.access",
                }
            ),
            _identity(),
        ]
    )
    fields = {**_FIELDS, "client_secret": SecretStr("fixture-secret")}
    async with database_sessions.begin() as session:
        item = await prepare_account(session, vault, actor_id, "https://x.com/demo", fields)
    bound = TypeAdapter(XAccount).validate_python(
        {**item.options, "credential_id": item.credential_id}
    )
    await access_reference(bound, vault, database_sessions)
    attempt = wire.streams[1].request.lower()
    assert b"authorization: basic " in attempt and b"client_secret=" not in attempt
    with pytest.raises(CredentialUnavailable):
        await access_reference(bound, vault, database_sessions, media=True)
    assert (await access_reference(bound, vault, database_sessions)).id == bound.credential_id
    assert len(wire.streams) == 3
