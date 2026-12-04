import asyncio
import json
import logging
import ssl
from collections.abc import Iterable
from dataclasses import dataclass, field
from unittest.mock import AsyncMock
from uuid import uuid4

import httpcore
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.adapters.viber import transport as viber_transport
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.inbound_adapters.viber.transport import request_viber_setup
from aelev_media_engine.security import egress
from aelev_media_engine.security.credentials import (
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.security.egress import CredentialReference, ExternalRequestError

PUBLIC = "1.1.1.1"
SCOPE = CredentialScope("github", "repo-1", "read")
URL = "https://api.example.net/v1/feed"
ORIGIN = "https://api.example.net"
TYPES = ("application/json",)
TOKEN = "fixture-only-key"


class Stream(httpcore.AsyncNetworkStream):
    def __init__(self, response: bytes, peer: tuple[str, int]) -> None:
        self._response = response
        self._peer = peer
        self.tls_hostname: str | None = None
        self.tls_context: ssl.SSLContext | None = None
        self.request = bytearray()
        self.closed = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        chunk, self._response = self._response[:max_bytes], self._response[max_bytes:]
        return chunk

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        assert self.tls_context is not None
        self.request.extend(buffer)

    async def aclose(self) -> None:
        self.closed = True

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.tls_hostname = server_hostname
        self.tls_context = ssl_context
        return self

    def get_extra_info(self, info: str) -> tuple[str, int] | None:
        return self._peer if info == "server_addr" else None


@dataclass
class Wire:
    responses: list[bytes] = field(default_factory=list)
    answers: list[tuple[str, ...]] = field(default_factory=list)
    peer: tuple[str, int] | None = None
    resolutions: list[tuple[str, int]] = field(default_factory=list)
    dials: list[tuple[str, int]] = field(default_factory=list)
    streams: list[Stream] = field(default_factory=list)

    async def resolve(self, host: str, port: int) -> tuple[str, ...]:
        self.resolutions.append((host, port))
        return self.answers.pop(0) if self.answers else (PUBLIC,)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.dials.append((host, port))
        stream = Stream(self.responses.pop(0), self.peer or (host, port))
        self.streams.append(stream)
        return stream


def response(status: int = 200, body: bytes = b"{}", *headers: bytes) -> bytes:
    result = [f"HTTP/1.1 {status} fixture".encode(), *headers]
    if status not in (204, 304):
        result.append(f"Content-Length: {len(body)}".encode())
    return b"\r\n".join(result + [b"", body])


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
    network = Wire()
    monkeypatch.setattr(egress, "_resolve_hostname", network.resolve)
    monkeypatch.setattr(httpcore, "AnyIOBackend", lambda: network)
    return network


async def test_pinned_dial_uses_original_tls_name_and_host(wire: Wire) -> None:
    wire.responses.append(response(200, b"{}", b"Content-Type: application/json; charset=utf-8"))
    expected_url = "https://api.example.net:8443/feed?q=fixture"
    result = await egress.request_external(
        SCOPE,
        expected_url,
        allowed_origins=("https://API.EXAMPLE.NET.:8443/",),
        allowed_content_types=TYPES,
        headers={"Accept": "application/vnd.github+json"},
    )
    assert result.url == expected_url and result.body == b"{}" and result.status_code == 200
    assert wire.resolutions == [("api.example.net", 8443)]
    assert wire.dials == [(PUBLIC, 8443)]
    stream = wire.streams[0]
    assert stream.tls_hostname == "api.example.net"
    assert stream.tls_context is not None
    assert stream.tls_context.check_hostname and stream.tls_context.verify_mode == ssl.CERT_REQUIRED
    assert b"host: api.example.net:8443\r\n" in stream.request.lower()
    assert b"accept: application/vnd.github+json\r\n" in stream.request.lower()
    assert b"accept-encoding: identity\r\n" in stream.request.lower()
    assert stream.closed
    assert "fixture" not in repr(result)


@pytest.mark.parametrize(
    "endpoint, code",
    [
        ("http://api.example.net/", "invalid_url"),
        ("https://account:password@api.example.net/", "invalid_url"),
        ("https://api.example.net/\r", "invalid_url"),
        ("https://api.example.net/#fragment", "invalid_url"),
        ("https://127.0.0.1/", "blocked_address"),
        ("https://10.1.1.1/", "blocked_address"),
        ("https://224.0.0.1/", "blocked_address"),
        ("https://[::1]/", "blocked_address"),
        ("https://[::ffff:1.1.1.1]/", "blocked_address"),
        ("https://[64:ff9b::1]/", "blocked_address"),
    ],
)
async def test_invalid_target_produces_no_connection(wire: Wire, endpoint: str, code: str) -> None:
    with pytest.raises(ExternalRequestError, match=f"^{code}$"):
        await egress.request_external(SCOPE, endpoint, allowed_content_types=TYPES)
    assert not wire.dials and not wire.resolutions


async def test_mixed_dns_answer_is_rejected_before_connection(wire: Wire) -> None:
    wire.answers.append((PUBLIC, "10.2.3.4"))
    with pytest.raises(ExternalRequestError, match="^blocked_address$"):
        await egress.request_external(SCOPE, URL, allowed_content_types=TYPES)
    assert wire.resolutions == [("api.example.net", 443)] and not wire.dials


async def test_allowlist_is_checked_before_dns(wire: Wire) -> None:
    with pytest.raises(ExternalRequestError, match="^blocked_origin$"):
        await egress.request_external(
            SCOPE, URL, allowed_origins=("https://other.example.net",), allowed_content_types=TYPES
        )
    assert not wire.dials and not wire.resolutions


async def test_actual_peer_must_match_before_tls_or_request_bytes(wire: Wire) -> None:
    wire.peer = ("8.8.8.8", 443)
    wire.responses.append(response())
    with pytest.raises(ExternalRequestError, match="^peer_mismatch$"):
        await egress.request_external(SCOPE, URL, allowed_content_types=TYPES)
    assert wire.dials == [(PUBLIC, 443)]
    assert not wire.streams[0].request and wire.streams[0].tls_hostname is None
    assert wire.streams[0].closed


async def test_redirect_resolves_the_destination_again(wire: Wire) -> None:
    wire.responses.append(response(302, b"", b"Location: /next"))
    wire.answers.extend([(PUBLIC,), ("192.168.1.1",)])
    before_request = AsyncMock()
    with pytest.raises(ExternalRequestError, match="^blocked_address$"):
        await egress.request_external(
            SCOPE, URL, allowed_content_types=TYPES, before_request=before_request
        )
    assert wire.resolutions == [("api.example.net", 443)] * 2 and wire.dials == [(PUBLIC, 443)]
    assert wire.streams[0].closed
    before_request.assert_awaited_once_with()


async def test_redirect_returns_the_final_verified_url(wire: Wire) -> None:
    wire.responses.extend(
        [
            response(302, b"", b"Location: https://feed.example.net/archive?q=opaque"),
            response(200, b"{}", b"Content-Type: application/json"),
        ]
    )
    result = await egress.request_external(SCOPE, URL, allowed_content_types=TYPES)
    assert result.url == "https://feed.example.net/archive?q=opaque"
    assert wire.resolutions == [("api.example.net", 443), ("feed.example.net", 443)]
    assert wire.streams[1].tls_hostname == "feed.example.net"
    assert "opaque" not in repr(result)


async def test_redirect_cannot_leave_configured_origins(wire: Wire) -> None:
    wire.responses.append(response(302, b"", b"Location: https://other.example.net/next"))
    before_request = AsyncMock()
    with pytest.raises(ExternalRequestError, match="^blocked_origin$"):
        await egress.request_external(
            SCOPE,
            URL,
            allowed_origins=(ORIGIN,),
            allowed_content_types=TYPES,
            before_request=before_request,
        )
    assert wire.resolutions == [("api.example.net", 443)] and len(wire.dials) == 1
    before_request.assert_awaited_once_with()


@pytest.mark.parametrize("allow_redirect", [True, False])
async def test_before_request_runs_after_dns_and_before_each_dial(
    wire: Wire, allow_redirect: bool
) -> None:
    wire.responses.extend(
        [
            response(302, b"", b"Location: /next"),
            response(200, b"{}", b"Content-Type: application/json"),
        ]
    )
    attempts = []

    async def before_request() -> None:
        attempts.append((len(wire.resolutions), len(wire.dials)))
        if len(attempts) == 2 and not allow_redirect:
            raise ValueError("Отложенный запрос")

    if allow_redirect:
        result = await egress.request_external(
            SCOPE, URL, allowed_content_types=TYPES, before_request=before_request
        )
        assert result.status_code == 200
        assert wire.dials == [(PUBLIC, 443)] * 2
    else:
        with pytest.raises(ValueError, match="^Отложенный запрос$"):
            await egress.request_external(
                SCOPE, URL, allowed_content_types=TYPES, before_request=before_request
            )
        assert wire.dials == [(PUBLIC, 443)]
    assert attempts == [(1, 0), (2, 1)]


async def test_redirect_limit(wire: Wire) -> None:
    wire.responses.append(response(302, b"", b"Location: /next"))
    with pytest.raises(ExternalRequestError, match="^too_many_redirects$"):
        await egress.request_external(SCOPE, URL, allowed_content_types=TYPES, max_redirects=0)
    assert len(wire.dials) == 1 and wire.streams[0].closed


async def test_credential_scope_mismatch_is_checked_before_resolution(wire: Wire) -> None:
    ref = CredentialReference(uuid4(), CredentialScope("github", "another", "read"), ORIGIN)
    with pytest.raises(ExternalRequestError, match="^credential_scope$"):
        await egress.request_external(SCOPE, URL, ref, allowed_content_types=TYPES)
    assert not wire.dials and not wire.resolutions


async def test_secret_is_resolved_per_same_origin_redirect(wire: Wire) -> None:
    wire.responses.extend(
        [
            response(302, b"", b"Location: /next"),
            response(200, b"{}", b"Content-Type: application/json"),
        ]
    )
    ref = CredentialReference(uuid4(), SCOPE, ORIGIN)
    vault = AsyncMock(spec=CredentialVault)
    vault.resolve.return_value = SecretStr(TOKEN)
    session = AsyncSession()
    result = await egress.request_external(
        SCOPE, URL, ref, vault=vault, session=session, allowed_content_types=TYPES
    )
    assert vault.resolve.await_count == 2
    vault.resolve.assert_awaited_with(session, ref.id, SCOPE)
    assert all(
        b"authorization: Bearer " + TOKEN.encode() in stream.request for stream in wire.streams
    )
    assert TOKEN not in repr(result)


async def test_credential_cannot_follow_cross_origin_redirect(wire: Wire) -> None:
    wire.responses.append(response(302, b"", b"Location: https://other.example.net/next"))
    ref = CredentialReference(uuid4(), SCOPE, ORIGIN)
    vault = AsyncMock(spec=CredentialVault)
    vault.resolve.return_value = SecretStr(TOKEN)
    with pytest.raises(ExternalRequestError, match="^credential_origin$"):
        await egress.request_external(
            SCOPE, URL, ref, vault=vault, session=AsyncSession(), allowed_content_types=TYPES
        )
    assert vault.resolve.await_count == 1 and wire.resolutions == [("api.example.net", 443)]
    assert len(wire.dials) == 1


async def test_vault_denial_causes_no_connection(wire: Wire) -> None:
    vault = AsyncMock(spec=CredentialVault)
    vault.resolve.side_effect = CredentialUnavailable()
    ref = CredentialReference(uuid4(), SCOPE, ORIGIN)
    with pytest.raises(ExternalRequestError, match="^credential_unavailable$"):
        await egress.request_external(
            SCOPE, URL, ref, vault=vault, session=AsyncSession(), allowed_content_types=TYPES
        )
    assert not wire.dials


@pytest.mark.parametrize("revoke_after_dials", [0, 1])
async def test_credential_revoked_during_admission_blocks_the_next_connection(
    wire: Wire, revoke_after_dials: int
) -> None:
    wire.responses.extend(
        [
            response(302, b"", b"Location: /next"),
            response(200, b"{}", b"Content-Type: application/json"),
        ]
    )
    vault = AsyncMock(spec=CredentialVault)
    vault.resolve.return_value = SecretStr(TOKEN)
    ref = CredentialReference(uuid4(), SCOPE, ORIGIN)

    async def before_request() -> None:
        if len(wire.dials) == revoke_after_dials:
            vault.resolve.side_effect = CredentialUnavailable()

    with pytest.raises(ExternalRequestError, match="^credential_unavailable$"):
        await egress.request_external(
            SCOPE,
            URL,
            ref,
            vault=vault,
            session=AsyncSession(),
            allowed_content_types=TYPES,
            before_request=before_request,
        )
    assert wire.dials == [(PUBLIC, 443)] * revoke_after_dials


@pytest.mark.postgres
async def test_transport_rechecks_stored_scope_and_revocation(
    migrated_schema: Settings, wire: Wire
) -> None:
    wire.responses.append(response(200, b"{}", b"Content-Type: application/json"))
    engine = create_engine(migrated_schema)
    sessions = create_sessions(engine)
    vault = CredentialVault({"fixture": b"x" * 32}, "fixture")
    try:
        async with sessions.begin() as session:
            identifier = await vault.store(session, SCOPE, SecretStr(TOKEN))
        allowed = CredentialReference(identifier, SCOPE, ORIGIN)
        false_scope = CredentialScope(SCOPE.provider, "another", SCOPE.operation)
        async with sessions() as session:
            with pytest.raises(ExternalRequestError, match="^credential_unavailable$"):
                await egress.request_external(
                    false_scope,
                    URL,
                    CredentialReference(identifier, false_scope, ORIGIN),
                    vault=vault,
                    session=session,
                    allowed_content_types=TYPES,
                )
            assert not wire.dials
            await egress.request_external(
                SCOPE, URL, allowed, vault=vault, session=session, allowed_content_types=TYPES
            )
        assert b"authorization: Bearer " + TOKEN.encode() in wire.streams[0].request
        async with sessions.begin() as session:
            await vault.revoke(session, identifier, SCOPE)
        async with sessions() as session:
            with pytest.raises(ExternalRequestError, match="^credential_unavailable$"):
                await egress.request_external(
                    SCOPE, URL, allowed, vault=vault, session=session, allowed_content_types=TYPES
                )
        assert len(wire.dials) == 1
    finally:
        await engine.dispose()


async def test_retry_and_pagination_metadata_exclude_error_body(wire: Wire) -> None:
    wire.responses.append(
        response(
            429,
            TOKEN.encode(),
            b"Content-Type: text/html",
            b"Retry-After: 60",
            b"Link: </next>; rel=next",
            b"X-RateLimit-Remaining: 0",
            b"Set-Cookie: upstream=secret",
            b"Authorization: Bearer upstream-secret",
        )
    )
    result = await egress.request_external(SCOPE, URL, allowed_content_types=TYPES)
    assert result.status_code == 429 and not result.body
    assert result.headers == {
        "content-type": "text/html",
        "retry-after": "60",
        "link": "</next>; rel=next",
        "x-ratelimit-remaining": "0",
    }


async def test_optional_debug_logging_never_outputs_raw_headers(
    wire: Wire, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="httpcore")
    wire.responses.append(
        response(
            200, b"{}", b"Content-Type: application/json", b"Set-Cookie: test=" + TOKEN.encode()
        )
    )
    result = await egress.request_external(SCOPE, URL, allowed_content_types=TYPES)
    assert result.status_code == 200
    assert TOKEN not in caplog.text
    logging.getLogger("httpcore.http11").debug("Probe outside the external request context")
    assert "Probe outside the external request context" in caplog.text


@pytest.mark.parametrize(
    "body, headers, code",
    [
        (b"{}", (b"Content-Type: text/html",), "unsupported_response"),
        (b"{}", (), "unsupported_response"),
        (
            b"{}",
            (b"Content-Type: application/json", b"Content-Encoding: gzip"),
            "unsupported_encoding",
        ),
        (b"abc", (b"Content-Type: application/json",), "response_too_large"),
    ],
)
async def test_body_constraints(
    wire: Wire, body: bytes, headers: tuple[bytes, ...], code: str
) -> None:
    wire.responses.append(response(200, body, *headers))
    with pytest.raises(ExternalRequestError, match=f"^{code}$"):
        await egress.request_external(SCOPE, URL, allowed_content_types=TYPES, max_body_bytes=2)
    assert wire.streams[0].closed


async def test_deadline_covers_resolution(monkeypatch: pytest.MonkeyPatch, wire: Wire) -> None:
    async def slow_resolve(host: str, port: int) -> tuple[str, ...]:
        await asyncio.sleep(1)
        return (PUBLIC,)

    monkeypatch.setattr(egress, "_resolve_hostname", slow_resolve)
    with pytest.raises(ExternalRequestError, match="^timeout$"):
        await egress.request_external(
            SCOPE, URL, allowed_content_types=TYPES, timeout_seconds=0.005
        )
    assert not wire.dials


async def test_viber_webhook_registration_delivers_token_only_to_viber(wire: Wire) -> None:
    token = "fixture-viber-token-81abc342"
    callback_url = "https://editorial.example.net/webhooks/viber/fixture"
    wire.responses.append(response(200, b'{"status":0}', b"Content-Type: application/json"))
    wire.responses.append(response(307, b"", b"Location: https://other.example.net/redirect"))

    result = await request_viber_setup("set_webhook", SecretStr(token), callback_url=callback_url)
    assert result.status_code == 200 and json.loads(result.body) == {"status": 0}
    headers, body = bytes(wire.streams[0].request).split(b"\r\n\r\n", 1)
    assert wire.streams[0].tls_hostname == "chatapi.viber.com"
    assert headers.startswith(b"POST /pa/set_webhook ")
    assert token.encode() not in headers
    assert json.loads(body) == {"auth_token": token, "url": callback_url}

    with pytest.raises(ExternalRequestError, match="too_many_redirects"):
        await request_viber_setup("set_webhook", SecretStr(token), callback_url=callback_url)
    assert wire.resolutions == [("chatapi.viber.com", 443)] * 2


async def test_viber_post_uses_the_pinned_channel_credential(
    wire: Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = SecretStr("fixture-channel-token-8df")
    scope = CredentialScope("viber", "fixture-scope", "publish")
    reference = CredentialReference(
        uuid4(), scope, viber_transport.VIBER_CHANNEL_ORIGIN, revision=b"viber-revision"
    )
    resolve = AsyncMock(return_value=token)
    monkeypatch.setattr(egress, "_resolve_credential", resolve)
    wire.responses.append(response(200, b'{"status":0}', b"Content-Type: application/json"))
    engine = create_engine(Settings(database_url=SecretStr("postgresql://test@localhost/media")))
    vault = CredentialVault({"test": bytes(32)}, "test")
    try:
        result = await viber_transport.request_viber_control_post(
            reference,
            vault=vault,
            credential_sessions=create_sessions(engine),
            sender_id="test-sender",
            text="*Title*\n\nText",
        )
    finally:
        await engine.dispose()
    assert result.status_code == 200
    assert resolve.await_args is not None and resolve.await_args.args[:3] == (
        scope,
        reference,
        vault,
    )
    headers, body = bytes(wire.streams[0].request).split(b"\r\n\r\n", 1)
    assert headers.startswith(b"POST /pa/post ")
    assert token.get_secret_value().encode() not in headers
    assert json.loads(body) == {
        "auth_token": token.get_secret_value(),
        "from": "test-sender",
        "type": "text",
        "text": "*Title*\n\nText",
    }
