import json
from dataclasses import asdict, replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_external_egress import Wire, response
from test_external_egress import wire as wire

from aelev_media_engine.adapters.mastodon.publisher import MastodonAccount, MastodonPublisher
from aelev_media_engine.editorial.image_api import DraftImageView
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.publication.automatic_transport import (
    AutomaticDeliveryRequest,
    PublicationURLVerifier,
)
from aelev_media_engine.publication.control_transport import (
    ControlDeliveryRequest,
    ControlObservation,
)
from aelev_media_engine.publication.publisher_runtime import configure_publication_runtime
from aelev_media_engine.security.credentials import (
    CredentialUnavailable,
    CredentialVault,
)

_ORIGIN = "https://mastodon.example"
_PROFILE = _ORIGIN + "/@aelev"
_ACCOUNT_ID = "7003"
_STATUS_ID = "4321"
_PERMALINK = f"{_PROFILE}/{_STATUS_ID}"
_RESERVED_AT = datetime(2026, 12, 4, 12, 0, 0, 123_456, tzinfo=UTC)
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


@pytest.fixture
def ordinary_request(request_data: ControlDeliveryRequest) -> AutomaticDeliveryRequest:
    return AutomaticDeliveryRequest(
        attempt_id=request_data.attempt_id,
        route_id=request_data.route_id,
        destination_id=uuid4(),
        destination_url=request_data.destination_url,
        language=request_data.language,
        credential_ref=request_data.credential_ref,
        title=request_data.title,
        text=request_data.text,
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
    assert first.provider_post_id is None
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
    assert result.provider_post_id == _STATUS_ID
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


@pytest.mark.parametrize(
    "created_at",
    ["2026-12-04T12:00:00.123Z", "2026-12-04T12:00:00Z", "2026-12-04T12:01:00.123Z"],
)
async def test_mastodon_validates_operator_link_through_the_configured_account_api(
    wire: Wire,
    vault: AsyncMock,
    ordinary_request: AutomaticDeliveryRequest,
    monkeypatch: pytest.MonkeyPatch,
    created_at: str,
) -> None:
    monkeypatch.setattr(CredentialVault, "from_environment", lambda: vault)
    other_ref = uuid4()
    accounts = [
        MastodonAccount(other_ref, _ORIGIN, f"{_ORIGIN}/@other", "7"),
        MastodonAccount(_REF, _ORIGIN, _PROFILE, _ACCOUNT_ID),
    ]
    monkeypatch.setenv(
        "AELEV_MEDIA_MASTODON_ACCOUNTS_JSON",
        json.dumps([asdict(account) for account in accounts], default=str),
    )
    monkeypatch.delenv("AELEV_MEDIA_TELEGRAM_CHANNELS_JSON", raising=False)
    adapter = configure_publication_runtime(async_sessionmaker(), {}).automatic_adapters["mastodon"]
    assert isinstance(adapter, PublicationURLVerifier)
    for unbound in (
        replace(ordinary_request, credential_ref=str(other_ref)),
        replace(ordinary_request, credential_ref=str(uuid4())),
    ):
        result = await adapter.verify_publication_url(unbound, _PERMALINK, reserved_at=_RESERVED_AT)
        assert result.state == "unknown"
    assert not wire.streams and not wire.resolutions

    wire.responses.extend(
        [
            _json(_SERVER_ACCOUNT),
            _status(url=_PERMALINK, created_at=created_at, edited_at=None),
            _source("Заголовок\n\nТекст"),
        ]
    )
    result = await adapter.verify_publication_url(
        ordinary_request, _PERMALINK, reserved_at=_RESERVED_AT
    )
    assert result.attempt_id == ordinary_request.attempt_id and result.destination_url == _PROFILE
    assert result.state == "published"
    assert result.provider_reference == f"mastodon:v1:{ordinary_request.attempt_id}:{_STATUS_ID}"
    assert result.provider_post_id == _STATUS_ID
    assert all(stream.tls_hostname == "mastodon.example" for stream in wire.streams)
    assert [bytes(stream.request).split(b" ", maxsplit=2)[:2] for stream in wire.streams] == [
        [b"GET", b"/api/v1/accounts/verify_credentials"],
        [b"GET", b"/api/v1/statuses/4321"],
        [b"GET", b"/api/v1/statuses/4321/source"],
    ]
    assert all(call.args[1:] == (_REF, _SCOPE) for call in vault.resolve.await_args_list)


async def test_mastodon_rejects_noncanonical_links_before_network_io(
    wire: Wire, vault: AsyncMock, ordinary_request: AutomaticDeliveryRequest
) -> None:
    adapter = make_publisher(vault)
    for url in (
        f"{_PERMALINK}?foo=1",
        f"{_PERMALINK}#fragment",
        f"{_PROFILE}/%34%33%32%31",
        f"{_PROFILE}/post-4321",
        f"{_PROFILE}/٤٣٢١",
        f"{_PERMALINK}/",
        f"{_ORIGIN}/@other/{_STATUS_ID}",
        f"https://token@mastodon.example/@aelev/{_STATUS_ID}",
        f"https://mastodon.example.evil/@aelev/{_STATUS_ID}",
        f"http://mastodon.example/@aelev/{_STATUS_ID}",
        f"{_PROFILE}/../{_STATUS_ID}",
    ):
        result = await adapter.verify_publication_url(
            ordinary_request, url, reserved_at=_RESERVED_AT
        )
        assert result.state == "unknown" and result.provider_reference is None
    assert not wire.streams and not wire.resolutions
    vault.revision.assert_not_awaited()


async def test_mastodon_link_keeps_unknown_for_old_or_mismatched_status(
    wire: Wire, vault: AsyncMock, ordinary_request: AutomaticDeliveryRequest
) -> None:
    adapter = make_publisher(vault)
    status = {"url": _PERMALINK, "created_at": "2026-12-04T12:00:01.123Z"}
    for changes in (
        {"created_at": "2026-12-04T11:59:59Z"},
        {"created_at": "2026-12-04T12:00:00.122Z"},
        {"created_at": "2026-12-04T12:00:01"},
        {"created_at": None},
        {"account": {**_SERVER_ACCOUNT, "id": "1"}},
        {"language": "en"},
        {"poll": {"id": _STATUS_ID}},
        {"quote": {"id": _STATUS_ID}},
        {"url": f"{_PROFILE}/1234"},
        {"id": "1234"},
    ):
        wire.responses.extend([_json(_SERVER_ACCOUNT), _status(**{**status, **changes})])
        result = await adapter.verify_publication_url(
            ordinary_request, _PERMALINK, reserved_at=_RESERVED_AT
        )
        assert result.state == "unknown" and result.provider_reference is None
    wire.responses.extend([_json(_SERVER_ACCOUNT), _status(**status), _source("Другой текст")])
    result = await adapter.verify_publication_url(
        ordinary_request, _PERMALINK, reserved_at=_RESERVED_AT
    )
    assert result.state == "unknown" and result.provider_reference is None
    assert result.provider_post_id is None
    assert not wire.responses
    assert all(bytes(stream.request).startswith(b"GET ") for stream in wire.streams)


@pytest.mark.parametrize(
    ("created_at", "edited_at"),
    [
        ("2026-12-04T12:01:00.124Z", None),
        ("2026-12-04T12:00:01.123Z", "2026-12-04T12:00:02.123Z"),
    ],
    ids=["later-copy", "edited-post"],
)
async def test_mastodon_link_rejects_later_or_edited_post_with_same_text(
    wire: Wire,
    vault: AsyncMock,
    ordinary_request: AutomaticDeliveryRequest,
    created_at: str,
    edited_at: str | None,
) -> None:
    source = _source("Заголовок\n\nТекст")
    wire.responses.extend(
        [
            _json(_SERVER_ACCOUNT),
            _status(url=_PERMALINK, created_at=created_at, edited_at=edited_at),
            source,
        ]
    )
    result = await make_publisher(vault).verify_publication_url(
        ordinary_request, _PERMALINK, reserved_at=_RESERVED_AT
    )
    assert result.state == "unknown" and result.provider_post_id is None
    assert wire.responses == [source]
