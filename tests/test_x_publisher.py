import base64
import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_external_egress import Wire
from test_external_egress import wire as wire
from test_publication_account_setups import actor_id as actor_id
from test_publication_account_setups import vault as vault
from test_x_accounts import _FIELDS, _identity, _refresh, _reply

from aelev_media_engine.adapters.x.account import XAccount, prepare_account
from aelev_media_engine.adapters.x.formatting import preview_format, validate_control_text
from aelev_media_engine.adapters.x.publisher import XPublisher
from aelev_media_engine.adapters.x.transport import X_ORIGIN, XTransport, rate_reset
from aelev_media_engine.editorial.image_api import DraftImageView
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import ControlDeliveryRequest
from aelev_media_engine.security import egress
from aelev_media_engine.security.credentials import CredentialVault
from aelev_media_engine.security.egress import (
    CredentialReference,
    ExternalRequestError,
    ExternalResponse,
)


@pytest.fixture
def account() -> XAccount:
    return XAccount(uuid4(), "https://x.com/test_user", "123", uuid4(), "v1:" + "a" * 64)


@pytest.fixture
def request_data(account: XAccount) -> AutomaticDeliveryRequest:
    return AutomaticDeliveryRequest(
        uuid4(),
        uuid4(),
        uuid4(),
        account.account_url,
        Language("en"),
        str(account.credential_id),
        "Title",
        "Text",
        source_url="https://example.org/article?ref=1",
        tags=("#Engineering",),
    )


def _response(
    status: int, data: Mapping[str, object], headers: dict[str, str] | None = None
) -> ExternalResponse:
    return ExternalResponse(
        status, "application/json", headers or {}, json.dumps({"data": data}).encode(), X_ORIGIN
    )


def test_url_weight_excludes_punctuation_and_email(request_data: AutomaticDeliveryRequest) -> None:
    text = "🙂 https://example.org/path?q=1, example.org/path! info@sample.org"
    preview = preview_format(replace(request_data, title=None, text=text, source_url=None, tags=()))
    assert preview.used == 2 + 2 * 23 + len(" , ! info@sample.org")


def test_limits_apply_to_rendered_payload_and_include_links_and_multicodepoint_emoji(
    request_data: AutomaticDeliveryRequest,
) -> None:
    request_data = replace(
        request_data,
        title=None,
        source_url="https://example.org/" + "long-path" * 100,
        tags=(),
        text="界" * 126 + " 👨‍👩‍👧‍👧",
    )
    preview = preview_format(request_data)
    assert (preview.used, preview.maximum, preview.unit) == (280, 280, "weighted")
    assert request_data.source_url is not None and preview.text.endswith(request_data.source_url)
    assert validate_control_text(None, preview.text) == preview.text
    for combined in ("🙂‍↔️", "🫱🏽‍🫲🏾", "🇷🇸"):
        assert preview_format(replace(request_data, text=combined, source_url=None)).used == 2
    assert (
        validate_control_text(None, "Compare $10 and $100 for $AB.C")
        == "Compare $10 and $100 for $AB.C"
    )
    with pytest.raises(ValueError, match="тикер"):
        validate_control_text("Compare $AAPL", "Prices of $MSFT")
    longer = preview_format(replace(request_data, text=request_data.text + "!"))
    assert longer.used == 281
    with pytest.raises(ValueError, match="281"):
        validate_control_text(None, longer.text)
    assert validate_control_text(None, "Un cafe\u0301") == "Un café"
    with pytest.raises(ValueError):
        validate_control_text(None, "x" * 500 + "\ufffe")
    with pytest.raises(ValueError):
        preview_format(replace(request_data, source_attribution="forward"))


async def test_x_lookup_requires_the_same_post_account_text_link_media_and_attempt(
    account: XAccount, request_data: AutomaticDeliveryRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = DraftImageView(
        id=uuid4(), media_type="image/png", size=2048, sha256="a" * 64, url="/ignored"
    )
    request_data = replace(request_data, image=image)
    adapter = XPublisher(account, MagicMock(), MagicMock(), MagicMock())
    create = AsyncMock(return_value=_response(201, {"id": "456"}))
    upload = AsyncMock(return_value=("777", "3_777"))
    monkeypatch.setattr(adapter, "_create_post", create)
    monkeypatch.setattr(adapter, "_upload_photo", upload)
    result = await adapter.publish(request_data)
    create.assert_awaited_once_with(
        preview_format(request_data).text, "777", attempt_id=request_data.attempt_id
    )
    assert result.state == "accepted"
    external = {
        "id": "456",
        "author_id": "123",
        "created_at": "2026-10-01T10:15:30.000Z",
        "text": "Title\n\nText\n\nhttps://t.co/abc\n\n#Engineering https://t.co/photo",
        "entities": {
            "urls": [{"url": "https://t.co/abc", "expanded_url": request_data.source_url}]
        },
        "attachments": {"media_keys": ["3_777"]},
    }
    get = AsyncMock(return_value=_response(200, external))
    monkeypatch.setattr(adapter, "_get_post", get)
    assert (
        await adapter.lookup(replace(request_data, attempt_id=uuid4()), result.provider_reference)
    ).state == "unknown"
    get.assert_not_called()
    verified = await adapter.lookup(request_data, result.provider_reference)
    assert verified.state == "published" and verified.provider_post_id == "456"
    assert verified.published_at == datetime(2026, 10, 1, 10, 15, 30, tzinfo=UTC)
    for field, value in (
        ("id", "888"),
        ("author_id", "888"),
        ("text", "Other"),
        ("attachments", {}),
        (
            "entities",
            {"urls": [{"url": "https://t.co/abc", "expanded_url": "https://example.org/other"}]},
        ),
    ):
        get.return_value = _response(200, {**external, field: value})
        assert (await adapter.lookup(request_data, result.provider_reference)).state == "unknown"
    get.return_value = _response(404, {})
    assert (await adapter.lookup(request_data, result.provider_reference)).state == "unknown"
    assert create.await_count == 1


@pytest.mark.parametrize(
    ("status", "rejection"),
    [
        (400, "invalid_post"),
        (401, "authentication"),
        (402, "payment_required"),
        (403, "permission"),
        (422, "invalid_post"),
        (503, None),
    ],
)
async def test_control_create_reports_only_definite_refusals(
    account: XAccount, monkeypatch: pytest.MonkeyPatch, status: int, rejection: str | None
) -> None:
    adapter = XPublisher(account, MagicMock(), MagicMock())
    request = ControlDeliveryRequest(
        uuid4(),
        uuid4(),
        account.account_url,
        Language("en"),
        str(account.credential_id),
        None,
        "Control post",
    )
    create = AsyncMock(return_value=_response(status, {"detail": "provider-private-details"}))
    monkeypatch.setattr(adapter, "_create_post", create)
    outcome = await adapter.publish(request)
    assert outcome.rejection == rejection
    assert outcome.state == ("absent" if rejection else "unknown")
    assert outcome.provider_reference is None
    assert "provider-private-details" not in outcome.model_dump_json()
    create.assert_awaited_once()


async def test_payment_refusal_allows_resending_only_before_x_accepts_the_post(
    account: XAccount, request_data: AutomaticDeliveryRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = XPublisher(account, MagicMock(), MagicMock())
    create = AsyncMock(side_effect=[_response(402, {}), _response(201, {"id": "456"})])
    monkeypatch.setattr(adapter, "_create_post", create)
    rejected = await adapter.publish(request_data)
    assert (rejected.state, rejected.rejection) == ("absent", "payment_required")

    accepted = await adapter.publish(request_data)
    monkeypatch.setattr(adapter, "_get_post", AsyncMock(return_value=_response(402, {})))
    pending = await adapter.lookup(request_data, accepted.provider_reference)
    assert pending.state == "unknown" and pending.rejection is None
    assert (
        pending.provider_reference == accepted.provider_reference and pending.retry_at is not None
    )
    assert create.await_count == 2


async def test_photo_payment_refusal_leaves_post_unsent(
    account: XAccount, request_data: AutomaticDeliveryRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = DraftImageView(
        id=uuid4(), media_type="image/png", size=2048, sha256="a" * 64, url="/image"
    )
    sessions = MagicMock()
    sessions.return_value.__aenter__.return_value.get = AsyncMock(return_value=MagicMock())
    adapter = XPublisher(account, MagicMock(), sessions, MagicMock())
    monkeypatch.setattr("aelev_media_engine.adapters.x.publisher.image_view", lambda record: image)
    monkeypatch.setattr(
        "aelev_media_engine.adapters.x.publisher.read_image", AsyncMock(return_value=b"photo")
    )
    monkeypatch.setattr("aelev_media_engine.adapters.x.publisher.access_reference", AsyncMock())
    monkeypatch.setattr(XTransport, "upload", AsyncMock(return_value=_response(402, {})))
    create = AsyncMock()
    monkeypatch.setattr(adapter, "_create_post", create)
    rejected = await adapter.publish(replace(request_data, image=image))
    assert (rejected.state, rejected.rejection) == ("absent", "payment_required")
    create.assert_not_awaited()


async def test_loss_of_create_receipt_and_rate_limiting(
    account: XAccount, request_data: AutomaticDeliveryRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = XPublisher(account, MagicMock(), MagicMock())
    create = AsyncMock(side_effect=ExternalRequestError("timeout"))
    get = AsyncMock()
    monkeypatch.setattr(adapter, "_create_post", create)
    monkeypatch.setattr(adapter, "_get_post", get)
    timed_out = await adapter.publish(request_data)
    assert timed_out.state == "unknown" and timed_out.provider_reference is None
    assert (await adapter.lookup(request_data, None)).state == "unknown"
    get.assert_not_called()
    create.reset_mock(side_effect=True)
    create.return_value = _response(429, {}, {"retry-after": "60"})
    limited = await adapter.publish(request_data)
    assert limited.state == "absent" and limited.rejection == "rate_limited" and limited.retry_at
    assert (await adapter.lookup(request_data, limited.provider_reference)).state == "unknown"
    assert (
        await adapter.lookup(request_data, f"x:rate:{request_data.attempt_id}:1")
    ).state == "absent"
    now = datetime.now(UTC)
    assert (
        rate_reset({"retry-after": "12", "x-rate-limit-reset": str(int(now.timestamp()) + 31)}, now)
        == int(now.timestamp()) + 31
    )
    assert create.await_count == 1 and not get.called


async def test_long_rate_limit_reschedules_without_reposting_or_losing_an_accepted_id(
    account: XAccount, request_data: AutomaticDeliveryRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = XPublisher(account, MagicMock(), MagicMock())
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(hours=2)
    create = AsyncMock(return_value=_response(429, {}, {"retry-after": "7200"}))
    get = AsyncMock()
    monkeypatch.setattr(adapter, "_create_post", create)
    monkeypatch.setattr(adapter, "_get_post", get)

    rejected = await adapter.publish(request_data)
    assert rejected.state == "absent" and rejected.rejection == "rate_limited"
    assert rejected.retry_at is not None and rejected.retry_at >= reset
    assert rejected.next_check_at(now + timedelta(seconds=30)) == rejected.retry_at
    # A receipt saved by an earlier release still observes the provider deadline.
    legacy = f"x:rate:{request_data.attempt_id}:{int(reset.timestamp())}"
    waiting = await adapter.lookup(request_data, legacy)
    assert waiting.state == "unknown" and waiting.retry_at == reset
    get.assert_not_called()

    create.return_value = _response(201, {"id": "456"})
    accepted = await adapter.publish(request_data)
    get.return_value = _response(429, {}, {"retry-after": format_datetime(reset, usegmt=True)})
    waiting = await adapter.lookup(request_data, accepted.provider_reference)
    assert waiting.state == "unknown" and waiting.retry_at == reset
    assert waiting.provider_reference == accepted.provider_reference
    assert waiting.next_check_at(now + timedelta(seconds=30)) == reset
    get.assert_awaited_once_with("456")
    assert create.await_count == 2


async def test_operator_link_verification_uses_timestamp_and_selected_account(
    account: XAccount, request_data: AutomaticDeliveryRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = XPublisher(account, MagicMock(), MagicMock())
    now = datetime.now(UTC)
    external = {
        "id": "456",
        "author_id": account.user_id,
        "text": preview_format(request_data).text,
        "created_at": now.isoformat(),
    }
    get = AsyncMock(return_value=_response(200, external))
    monkeypatch.setattr(adapter, "_get_post", get)
    assert (
        await adapter.verify_publication_url(
            request_data, "https://x.com/other/status/456", reserved_at=now
        )
    ).state == "unknown"
    get.assert_not_called()
    url = account.account_url + "/status/456"
    assert (
        await adapter.verify_publication_url(request_data, url, reserved_at=now)
    ).state == "published"
    assert (
        await adapter.verify_publication_url(
            request_data, url, reserved_at=now - timedelta(hours=1)
        )
    ).state == "unknown"


async def test_real_transport_sends_image_and_payload_only_to_the_x_api(
    account: XAccount, wire: Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    credential = CredentialReference(account.credential_id, account.scope, X_ORIGIN, b"fixture")
    transport = XTransport(MagicMock(), MagicMock())
    monkeypatch.setattr(egress, "_authorization", AsyncMock(return_value="Bearer fixture"))
    body = b'{"data":{"id":"456"}}'
    reply = (
        b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\nContent-Length: "
        + str(len(body)).encode()
        + b"\r\n\r\n"
        + body
    )
    wire.responses.extend(
        [
            reply,
            reply,
            b"HTTP/1.1 302 Found\r\nLocation: https://other.example/path\r\n"
            b"Content-Length: 0\r\n\r\n",
        ]
    )
    photo = b"fixture image" * 100_000
    assert (await transport.upload(credential, photo)).status_code == 201
    assert (await transport.create(credential, "Post", "777")).status_code == 201
    with pytest.raises(ExternalRequestError, match="too_many_redirects"):
        await transport.get(credential, "456")
    assert wire.resolutions == [("api.x.com", 443)] * 3

    def payload(index: int) -> dict[str, object]:
        body = json.loads(wire.streams[index].request.split(b"\r\n\r\n", 1)[1])
        assert isinstance(body, dict)
        return body

    assert wire.streams[0].request.startswith(b"POST /2/media/upload ")
    assert payload(0) == {
        "media": base64.b64encode(photo).decode(),
        "media_category": "tweet_image",
    }
    assert wire.streams[1].request.startswith(b"POST /2/tweets ")
    assert payload(1) == {"text": "Post", "media": {"media_ids": ["777"]}}
    assert b"Authorization: Bearer fixture".lower() in wire.streams[1].request.lower()
    with pytest.raises(ExternalRequestError):
        await transport.get(credential, "123/../../private")
    with pytest.raises(ExternalRequestError):
        await transport.get(replace(credential, origin="https://wrong.test"), "123")
    assert len(wire.resolutions) == 3


@pytest.mark.postgres
async def test_publisher_uses_the_scoped_refreshed_account_through_its_transport(
    request_data: AutomaticDeliveryRequest,
    database_sessions: async_sessionmaker[AsyncSession],
    vault: CredentialVault,
    actor_id: UUID,
    wire: Wire,
) -> None:
    destination = "https://x.com/demo"
    wire.responses.extend(
        [
            _identity(),
            _refresh(),
            _identity(),
            _reply({"data": {"id": "456"}}, 201),
            _reply(
                {
                    "data": {
                        "id": "456",
                        "author_id": "81",
                        "created_at": "2026-10-01T10:00:00Z",
                        "text": "Read https://t.co/a and https://t.co/b.",
                        "entities": {
                            "urls": [
                                {"url": "https://t.co/a", "expanded_url": "http://example.com/"},
                                {"url": "https://t.co/b", "expanded_url": "https://example.org/"},
                            ]
                        },
                    }
                }
            ),
        ]
    )
    async with database_sessions.begin() as session:
        prepared = await prepare_account(session, vault, actor_id, destination, _FIELDS)
    account = TypeAdapter(XAccount).validate_python(
        {**prepared.options, "credential_id": prepared.credential_id}
    )
    publisher = XPublisher(account, vault, database_sessions)
    post = replace(
        request_data,
        title=None,
        text="Read example.com and https://example.org.",
        source_url=None,
        tags=(),
        credential_ref=str(account.credential_id),
        destination_url=destination,
    )
    created = await publisher.publish(post)
    assert created.state == "accepted"
    found = await publisher.lookup(post, created.provider_reference)
    assert (found.state, found.provider_post_id) == ("published", "456")
    assert len(wire.streams) == 5
    assert wire.streams[3].request.startswith(b"POST /2/tweets ")
    assert wire.streams[4].request.startswith(b"GET /2/tweets/456?")
    for stream in wire.streams[3:]:
        assert stream.tls_hostname == "api.x.com"
        assert b"bearer new-access" in stream.request.lower()
