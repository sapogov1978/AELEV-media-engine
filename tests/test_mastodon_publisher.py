import json
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_external_egress import Wire, response
from test_external_egress import wire as wire

from aelev_media_engine.editorial.image_api import DraftImageView
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import (
    ControlDeliveryRequest,
    ControlObservation,
)
from aelev_media_engine.publication.mastodon import MastodonAccount, MastodonPublisher
from aelev_media_engine.security.credentials import (
    CredentialUnavailable,
    CredentialVault,
)

_ORIGIN = "https://mastodon.example"
_PROFILE = _ORIGIN + "/@aelev"
_ACCOUNT_ID = "7003"
_STATUS_ID = "4321"
_TEST_TOKEN = "fixture-mastodon-only"
_REF = UUID("664ddb16-14ad-4c59-a749-81a857184a28")
_SCOPE = MastodonAccount(_REF, _ORIGIN, _PROFILE, _ACCOUNT_ID).scope
_SERVER_ACCOUNT = {"id": _ACCOUNT_ID, "url": _PROFILE}
_VERSION = b"frozen-version"


def make_publisher(vault: CredentialVault) -> MastodonPublisher:
    account = MastodonAccount(_REF, _ORIGIN, _PROFILE, _ACCOUNT_ID)
    return MastodonPublisher(account, vault, async_sessionmaker())


@pytest.fixture
def vault() -> AsyncMock:
    fake = AsyncMock(spec=CredentialVault)
    fake.revision.return_value = _VERSION
    fake.resolve.return_value = SecretStr(_TEST_TOKEN)
    return fake


@pytest.fixture
def request_data() -> ControlDeliveryRequest:
    return ControlDeliveryRequest(
        uuid4(), uuid4(), _PROFILE, Language.RU, str(_REF), "Заголовок", "Текст"
    )


def _json(value: object, status: int = 200) -> bytes:
    return response(status, json.dumps(value).encode(), b"Content-Type: application/json")


def _status(**changes: object) -> bytes:
    payload: dict[str, object] = {
        "id": _STATUS_ID,
        "account": _SERVER_ACCOUNT,
        "language": "ru",
        "visibility": "public",
        "spoiler_text": "",
        "media_attachments": [],
        "reblog": None,
        "in_reply_to_id": None,
    }
    return _json({**payload, **changes})


def _source(text: str) -> bytes:
    return _json({"id": _STATUS_ID, "text": text, "spoiler_text": ""})


async def test_mastodon_post_is_accepted_until_fresh_peer_pinned_lookup_of_exact_source(
    wire: Wire, vault: AsyncMock, request_data: ControlDeliveryRequest
) -> None:
    wire.responses.extend(
        [
            _json(_SERVER_ACCOUNT),
            _status(),
            _json(_SERVER_ACCOUNT),
            _status(),
            _source("Заголовок\n\nТекст"),
        ]
    )
    adapter = make_publisher(vault)
    first = await adapter.publish(request_data)
    assert first.state == "accepted" and first.provider_reference is not None
    wire_request = bytes(wire.streams[1].request)
    headers, body = wire_request.split(b"\r\n\r\n", maxsplit=1)
    assert headers.startswith(b"POST /api/v1/statuses HTTP/1.1\r\n")
    assert f"idempotency-key: {request_data.attempt_id}".encode() in headers.lower()
    assert b"authorization: Bearer " + _TEST_TOKEN.encode() in headers
    assert json.loads(body) == {
        "status": "Заголовок\n\nТекст",
        "language": "ru",
        "visibility": "public",
        "spoiler_text": "",
    }

    resumed = ControlObservation.model_validate_json(first.model_dump_json())
    result = await make_publisher(vault).lookup(request_data, resumed.provider_reference)
    assert result.state == "published" and result.provider_reference == first.provider_reference
    assert all(stream.tls_hostname == "mastodon.example" for stream in wire.streams)
    assert [bytes(stream.request).split(b" ", maxsplit=2)[:2] for stream in wire.streams] == [
        [b"GET", b"/api/v1/accounts/verify_credentials"],
        [b"POST", b"/api/v1/statuses"],
        [b"GET", b"/api/v1/accounts/verify_credentials"],
        [b"GET", b"/api/v1/statuses/4321"],
        [b"GET", b"/api/v1/statuses/4321/source"],
    ]
    assert all(call.args[1:] == (_REF, _SCOPE) for call in vault.resolve.await_args_list)
    assert all(
        call.kwargs == {"expected_revision": _VERSION} for call in vault.resolve.await_args_list
    )


async def test_mastodon_publish_refuses_mismatched_account_and_rotated_vault_credential(
    wire: Wire, vault: AsyncMock, request_data: ControlDeliveryRequest
) -> None:
    adapter = make_publisher(vault)
    wrong_target = replace(request_data, destination_url="https://other.example/@aelev")
    wrong_reference = replace(request_data, credential_ref=str(uuid4()))
    assert (await adapter.publish(wrong_target)).state == "unknown"
    assert (await adapter.publish(wrong_reference)).state == "unknown"
    assert not wire.streams
    wire.responses.append(_json({**_SERVER_ACCOUNT, "id": "other-account"}))
    assert (await adapter.publish(request_data)).state == "unknown"
    assert len(wire.streams) == 1

    wire.responses.append(_json(_SERVER_ACCOUNT))
    vault.resolve.side_effect = (SecretStr(_TEST_TOKEN), CredentialUnavailable())
    assert (await adapter.publish(request_data)).state == "unknown"
    assert len(wire.streams) == 2
    assert all(bytes(stream.request).startswith(b"GET ") for stream in wire.streams)


@pytest.mark.postgres
async def test_mastodon_rejects_credential_for_old_actor_before_network_io(
    wire: Wire,
    database_sessions: async_sessionmaker[AsyncSession],
    request_data: ControlDeliveryRequest,
) -> None:
    vault = CredentialVault({"test": b"a" * 32}, "test")
    configured = MastodonAccount(_REF, _ORIGIN, _PROFILE, _ACCOUNT_ID)
    async with database_sessions.begin() as session:
        credential_id = await vault.store(session, configured.scope, SecretStr(_TEST_TOKEN))
    configured = replace(configured, credential_id=credential_id)
    request = replace(request_data, credential_ref=str(credential_id))
    changed = replace(configured, account_id="7004")
    assert configured.scope != changed.scope
    assert configured.scope == replace(configured, credential_id=uuid4()).scope
    adapter = MastodonPublisher(changed, vault, database_sessions)
    assert adapter.permits_target(request)
    assert (await adapter.publish(request)).state == "unknown"
    assert not wire.streams and not wire.resolutions


async def test_mastodon_sends_no_post_and_keeps_uncertain_operation_without_its_own_proof(
    wire: Wire, vault: AsyncMock, request_data: ControlDeliveryRequest
) -> None:
    adapter = make_publisher(vault)
    assert (await adapter.lookup(request_data, None)).state == "unknown"
    assert (await adapter.lookup(request_data, f"mastodon:v1:{uuid4()}:12")).state == "unknown"
    assert not wire.streams
    receipt = f"mastodon:v1:{request_data.attempt_id}:{_STATUS_ID}"
    wire.responses.extend([_json(_SERVER_ACCOUNT), response(404)])
    assert (await adapter.lookup(request_data, receipt)).state == "unknown"
    wire.responses.extend([_json(_SERVER_ACCOUNT), _status(), _source("отредактированный текст")])
    assert (await adapter.lookup(request_data, receipt)).state == "unknown"
    assert all(bytes(stream.request).startswith(b"GET ") for stream in wire.streams)


async def test_mastodon_supports_explicit_link_but_refuses_formats_it_cannot_keep(
    wire: Wire, vault: AsyncMock, request_data: ControlDeliveryRequest
) -> None:
    adapter = make_publisher(vault)
    ordinary = AutomaticDeliveryRequest(
        attempt_id=request_data.attempt_id,
        route_id=request_data.route_id,
        destination_id=uuid4(),
        destination_url=_PROFILE,
        language=Language.SR_LATN,
        credential_ref=str(_REF),
        title="Naslov",
        text="Tekst",
        source_url="https://source.example/news",
        source_attribution="link",
    )
    assert adapter.supports_content(ordinary)
    image = DraftImageView(
        id=uuid4(),
        media_type="image/png",
        size=42,
        sha256="a" * 64,
        url="/api/v1/content/draft/images/image",
    )
    for unsupported in (
        replace(ordinary, image=image),
        replace(ordinary, source_attribution="forward"),
        replace(ordinary, editorial_tag="AELEV-development"),
        replace(ordinary, text="x" * 501),
    ):
        assert not adapter.supports_content(unsupported)
        assert (await adapter.publish(unsupported)).state == "unknown"
    assert not wire.streams
    wire.responses.extend([_json(_SERVER_ACCOUNT), _status(language="sr")])
    outcome = await adapter.publish(ordinary)
    assert outcome.state == "accepted"
    assert json.loads(bytes(wire.streams[1].request).split(b"\r\n\r\n")[1])["status"] == (
        "Naslov\n\nTekst\n\nhttps://source.example/news"
    )


async def test_mastodon_post_redirect_is_never_followed(
    wire: Wire, vault: AsyncMock, request_data: ControlDeliveryRequest
) -> None:
    wire.responses.extend([_json(_SERVER_ACCOUNT), response(307, b"", b"Location: /different")])
    result = await make_publisher(vault).publish(request_data)
    assert result.state == "unknown"
    assert len(wire.streams) == 2 and len(wire.dials) == 2
    assert bytes(wire.streams[1].request).startswith(b"POST /api/v1/statuses ")
