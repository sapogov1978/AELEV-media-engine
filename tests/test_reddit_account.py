import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_external_egress import PUBLIC, Wire, response
from test_external_egress import wire as wire

from aelev_media_engine.adapters.reddit.account import (
    RedditAccount,
    authorized_request,
    normalize_destination,
    prepare_account,
)
from aelev_media_engine.adapters.reddit.transport import (
    installation,
    retry_deadline,
    validate_token,
)
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.registry import (
    InvalidPlatformAccount,
    PlatformAccountUnavailable,
)
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault
from aelev_media_engine.security.egress import ExternalRequestError
from aelev_media_engine.security.models import Actor, Credential

_ORIGIN = "https://aelev-demo-abc123-external.devvit.net"
_COMMUNITY = "https://www.reddit.com/r/aelev_test"
_TOKEN = "devvit_at_fixture_secret"
_READY = {"community": "aelev_test", "community_id": "t5_abc123", "state": "ready"}


@pytest.mark.parametrize(
    "invalid",
    [
        "https://example.org/r/aelev_test",
        "https://www.reddit.com.evil.org/r/aelev_test",
        "https://www.reddit.com@evil.org/r/aelev_test",
        "https://www.reddit.com/u/aelev_test",
        "https://www.reddit.com/r/aelev_test/comments/xyz/",
        "https://www.reddit.com/r/aelev_test?redirect=https://example.org",
        "https://www.reddit.com/r/aelev_test\n",
    ],
)
def test_strict_destination_and_installation(invalid: str) -> None:
    assert normalize_destination(invalid) is None
    assert normalize_destination("https://old.reddit.com/r/AELEV_TEST/") == _COMMUNITY
    assert installation(_ORIGIN + "/") == (_ORIGIN, "t5_abc123")
    for untrusted in (
        f"{_ORIGIN}.example.org",
        f"{_ORIGIN}:443",
        f"{_ORIGIN}/external/media-engine/v1/ready",
        f"{_ORIGIN}?key=x",
        "https://aelev-demo-abc123.devvit.net",
    ):
        with pytest.raises(ValueError):
            installation(untrusted)
    validate_token(SecretStr(_TOKEN))
    with pytest.raises(ValueError):
        validate_token(SecretStr(f"{_TOKEN}\r\nX-Injected: test"))


def test_retry_after_accepts_delta_and_http_date() -> None:
    now = datetime(2026, 12, 11, 22, 0, tzinfo=UTC)
    assert retry_deadline({"retry-after": "13"}, now) == now + timedelta(seconds=13)
    assert retry_deadline({"retry-after": "Fri, 11 Dec 2026 22:00:20 GMT"}, now) == (
        now + timedelta(seconds=20)
    )
    assert retry_deadline({"retry-after": "unknown"}, now) is None


async def _actor(sessions: async_sessionmaker[AsyncSession]) -> UUID:
    actor_id = uuid4()
    async with sessions.begin() as session:
        session.add(
            Actor(
                id=actor_id,
                login="reddit_test",
                password_hash="fixture",
                enabled=True,
                created_at=utc_now(),
            )
        )
    return actor_id


def _wire_reply(body: dict[str, str]) -> bytes:
    return response(200, json.dumps(body).encode(), b"Content-Type: application/json")


@pytest.mark.postgres
async def test_configured_bridge_posts_only_bound_community_with_pinned_tls(
    database_sessions: async_sessionmaker[AsyncSession], wire: Wire
) -> None:
    actor_id = await _actor(database_sessions)
    vault = CredentialVault({"v1": bytes(range(32))}, "v1")
    fields = {
        "installation_url": SecretStr(_ORIGIN + "/"),
        "token": SecretStr(_TOKEN),
        "flair": SecretStr("Engineering"),
    }
    wire.responses.extend([_wire_reply(_READY), _wire_reply({**_READY, "state": "accepted"})])
    async with database_sessions.begin() as session:
        config = await prepare_account(session, vault, actor_id, _COMMUNITY, fields)
        record = await session.get(Credential, config.credential_id)
        assert record is not None and record.ciphertext
        assert _TOKEN.encode() not in record.ciphertext

    account = RedditAccount(
        config.credential_id, _COMMUNITY, "aelev_test", "t5_abc123", _ORIGIN, "Engineering"
    )
    assert config.options["community_id"] == account.community_id
    assert _TOKEN not in repr(config) and _TOKEN not in repr(account)
    attempt_id = str(uuid4())
    await authorized_request(
        account,
        vault,
        database_sessions,
        "publish",
        {
            "attempt_id": attempt_id,
            "body": "Пример 🔎",
            "title": "Example",
        },
    )
    host = "aelev-demo-abc123-external.devvit.net"
    assert wire.resolutions == [(host, 443)] * 2
    assert wire.dials == [(PUBLIC, 443)] * 2
    for stream in wire.streams:
        assert stream.tls_hostname == host
        assert f"authorization: bearer {_TOKEN}".encode() in stream.request.lower()
    ready, publish = (bytes(item.request) for item in wire.streams)
    assert ready.startswith(b"POST /external/media-engine/v1/ready HTTP")
    assert publish.startswith(b"POST /external/media-engine/v1/publish HTTP")
    assert f"idempotency-key: {attempt_id}".encode() in publish.lower()
    assert json.loads(publish.split(b"\r\n\r\n", 1)[1]) == {
        "attempt_id": attempt_id,
        "body": "Пример 🔎",
        "title": "Example",
        "community": "aelev_test",
        "community_id": "t5_abc123",
        "flair": "Engineering",
    }

    with pytest.raises(ExternalRequestError, match="credential_scope"):
        await authorized_request(
            account,
            vault,
            database_sessions,
            "publish",
            {
                "attempt_id": attempt_id,
                "community": "other",
            },
        )
    async with database_sessions.begin() as session:
        await vault.revoke(session, account.credential_id, account.scope)
    with pytest.raises(CredentialUnavailable):
        await authorized_request(account, vault, database_sessions, "ready")
    assert len(wire.streams) == 2


@pytest.mark.parametrize(
    ("reply", "error", "message"),
    [
        ({**_READY, "community_id": "t5_other"}, InvalidPlatformAccount, "для этого сообщества"),
        (
            {"community": "aelev_test", "state": "refused", "reason": "temporary_failure"},
            PlatformAccountUnavailable,
            "Повторите позже",
        ),
    ],
)
@pytest.mark.postgres
async def test_ready_rolls_back_secret_on_mismatch_or_unavailable_installation(
    database_sessions: async_sessionmaker[AsyncSession],
    wire: Wire,
    reply: dict[str, str],
    error: type[Exception],
    message: str,
) -> None:
    actor_id = await _actor(database_sessions)
    vault = CredentialVault({"v1": bytes(range(32))}, "v1")
    fields = {"installation_url": SecretStr(_ORIGIN), "token": SecretStr(_TOKEN)}
    wire.responses.append(_wire_reply(reply))
    with pytest.raises(error, match=message):
        async with database_sessions.begin() as session:
            await prepare_account(session, vault, actor_id, _COMMUNITY, fields)
    async with database_sessions() as session:
        assert (await session.scalar(select(func.count()).select_from(Credential))) == 0
