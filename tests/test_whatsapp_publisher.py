import json
from base64 import b64encode
from dataclasses import replace
from hashlib import sha256
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import SecretStr
from test_external_egress import PUBLIC, Wire, response
from test_external_egress import wire as wire

from aelev_media_engine.adapters.whatsapp import transport
from aelev_media_engine.adapters.whatsapp.account import WhatsAppAccount
from aelev_media_engine.adapters.whatsapp.publisher import WhatsAppPublisher, receipt_message_id
from aelev_media_engine.editorial.image_api import image_view
from aelev_media_engine.editorial.image_storage import ImageStorageUnavailable
from aelev_media_engine.editorial.models import DraftImage, Language
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import ControlDeliveryRequest
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse

_CHANNEL = "1234567890123@newsletter"
_URL = "https://whatsapp.com/channel/abcdefghijklmnopqrstuvwx"
_ID = "3EB012345ABC0123"
_TOKEN = SecretStr("synthetic-credential")

type PublisherFixture = tuple[WhatsAppPublisher, ControlDeliveryRequest]


def _reply(data: object, status: int = 200) -> ExternalResponse:
    return ExternalResponse(
        status, "application/json", {}, json.dumps(data).encode(), transport.ORIGIN
    )


@pytest.fixture
def publisher() -> PublisherFixture:
    account = WhatsAppAccount(uuid4(), _URL, _CHANNEL)
    vault = MagicMock(resolve=AsyncMock(return_value=_TOKEN))
    request = ControlDeliveryRequest(
        uuid4(), uuid4(), _URL, Language.RU, account.credential_ref, None, "Пост"
    )
    return WhatsAppPublisher(MagicMock(), [account], vault=vault), request


def _message(**fields: object) -> dict[str, object]:
    return {
        "id": _ID,
        "chat_id": _CHANNEL,
        "from_me": True,
        "type": "text",
        "text": {"body": "Пост"},
        "timestamp": 1796793600,
        **fields,
    }


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, "unknown"),
        ({"status": "delivered"}, "published"),
        ({"status": "pending"}, "unknown"),
        ({"status": "failed"}, "absent"),
        ({"status": "failed", "timestamp": None}, "unknown"),
        ({"from_me": False}, "unknown"),
        ({"chat_id": "99999999999@newsletter"}, "unknown"),
        ({"id": "other"}, "unknown"),
        ({"text": {"body": "Другой пост"}}, "unknown"),
    ],
)
async def test_confirm_only_matching_history(
    publisher: PublisherFixture,
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, object],
    expected: str,
) -> None:
    adapter, request = publisher
    gateway = AsyncMock(
        side_effect=[
            _reply({"sent": True, "message": _message(status="sent")}),
            _reply({"messages": [_message(**overrides)]}),
            _reply({"error": {"code": 404, "message": "not found"}}, 404),
        ]
    )
    monkeypatch.setattr(transport, "_request", gateway)
    result = await adapter.publish(request)
    assert result.state == "accepted"
    assert receipt_message_id(result.provider_reference, request.attempt_id, _CHANNEL) == _ID
    outcome = await adapter.lookup(request, result.provider_reference)
    assert outcome.state == expected
    assert outcome.provider_post_id == (_ID if expected == "published" else None)
    assert gateway.await_args_list[0].args == (
        _TOKEN,
        "/messages/text",
        {"to": _CHANNEL, "body": "Пост", "no_link_preview": True},
    )
    assert gateway.await_args_list[1].args == (
        _TOKEN,
        "/newsletters/1234567890123%40newsletter/messages?count=100",
    )
    assert sum(len(call.args) == 3 for call in gateway.await_args_list) == 1


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, "invalid_post"),
        (401, "authentication"),
        (402, "payment_required"),
        (403, "permission"),
        (429, "rate_limited"),
        (500, None),
    ],
)
async def test_confirmed_refusals(
    publisher: PublisherFixture, monkeypatch: pytest.MonkeyPatch, status: int, expected: str | None
) -> None:
    adapter, request = publisher
    monkeypatch.setattr(
        transport,
        "_request",
        AsyncMock(
            return_value=_reply({"error": {"code": status, "message": "request failed"}}, status)
        ),
    )
    result = await adapter.publish(request)
    assert result.rejection == expected
    assert result.state == ("absent" if expected else "unknown")


async def test_no_repeat_on_ambiguous_response_or_missing_receipt(
    publisher: PublisherFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, request = publisher
    gateway = AsyncMock(side_effect=[ExternalRequestError("timeout"), _reply({"sent": True}, 402)])
    monkeypatch.setattr(transport, "_request", gateway)
    assert (await adapter.publish(request)).state == "unknown"
    assert (await adapter.lookup(request, None)).state == "unknown"
    assert (
        await adapter.lookup(request, f"whatsapp:v1:{uuid4()}:{_CHANNEL}:{_ID}")
    ).state == "unknown"
    gateway.assert_awaited_once()
    assert (await adapter.publish(replace(request, attempt_id=uuid4()))).state == "unknown"


async def test_old_receipt_verified_by_message_id(
    publisher: PublisherFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, request = publisher
    message_id = "3EB01234-5ABC0123"
    reference = f"whatsapp:v1:{request.attempt_id}:{_CHANNEL}:{message_id}"
    gateway = AsyncMock(return_value=_reply(_message(id=message_id, status="sent")))
    monkeypatch.setattr(transport, "_request", gateway)
    assert (await adapter.lookup(request, reference)).state == "published"
    assert gateway.await_args is not None
    gateway.assert_awaited_once_with(_TOKEN, f"/messages/{message_id}")


@pytest.mark.parametrize("recipient", ["12345678901", "12345678901@g.us", "https://elsewhere.test"])
async def test_transport_blocks_other_recipient_types(
    monkeypatch: pytest.MonkeyPatch, recipient: str
) -> None:
    gateway = AsyncMock()
    monkeypatch.setattr(transport, "_request", gateway)
    with pytest.raises(ValueError):
        await transport.send_newsletter_post(_TOKEN, recipient, "Пост", None)
    gateway.assert_not_awaited()


async def test_private_image_checked_on_send_and_on_read(monkeypatch: pytest.MonkeyPatch) -> None:
    account = WhatsAppAccount(uuid4(), _URL, _CHANNEL)
    content = b"fixture-private-content"
    record = DraftImage(
        id=uuid4(),
        draft_id=uuid4(),
        size=len(content),
        media_type="image/png",
        sha256=sha256(content).hexdigest(),
    )
    sessions = MagicMock()
    sessions.return_value.__aenter__.return_value.get.return_value = record
    storage = AsyncMock()
    storage.get.side_effect = [ImageStorageUnavailable(), content]
    vault = MagicMock(resolve=AsyncMock(return_value=_TOKEN))
    publisher = WhatsAppPublisher(sessions, [account], storage, vault=vault)
    request = AutomaticDeliveryRequest(
        uuid4(),
        uuid4(),
        uuid4(),
        _URL,
        Language.RU,
        account.credential_ref,
        None,
        "Пост",
        image=image_view(record),
    )
    image = _message(type="image", status="sent", image={"id": "file-one", "caption": "Пост"})
    other_image = {**image, "image": {"id": "file-two", "caption": "Пост"}}
    gateway = AsyncMock(
        side_effect=[
            _reply({"sent": True, "message": image}),
            _reply({"messages": [other_image]}),
            _reply({"messages": [image]}),
        ]
    )
    monkeypatch.setattr(transport, "_request", gateway)
    assert (await publisher.publish(request)).rejection == "temporary_failure"
    gateway.assert_not_awaited()
    accepted = await publisher.publish(request)
    assert accepted.state == "accepted"
    assert gateway.await_args is not None
    assert gateway.await_args.args == (
        _TOKEN,
        "/messages/image",
        {
            "to": _CHANNEL,
            "caption": "Пост",
            "media": "data:image/png;name=photo.png;base64," + b64encode(content).decode(),
            "no_encode": True,
        },
    )
    wrong = await publisher.lookup(request, accepted.provider_reference)
    assert wrong.state == "unknown"
    confirmed = await publisher.lookup(request, accepted.provider_reference)
    assert confirmed.state == "published"


async def test_provider_transport_sends_only_to_pinned_origin(wire: Wire) -> None:
    wire.responses.append(response(200, b'{"sent":true}', b"Content-Type: application/json"))
    await transport.send_newsletter_post(_TOKEN, _CHANNEL, "Пост", None)
    assert wire.resolutions == [("gate.whapi.cloud", 443)]
    assert wire.dials == [(PUBLIC, 443)]
    assert wire.streams[0].tls_hostname == "gate.whapi.cloud"
    headers, body = bytes(wire.streams[0].request).split(b"\r\n\r\n", 1)
    assert headers.startswith(b"POST /messages/text HTTP/1.1")
    assert b"authorization: Bearer synthetic-credential" in headers
    assert json.loads(body)["to"] == _CHANNEL


async def test_provider_redirect_cannot_receive_a_token(wire: Wire) -> None:
    wire.responses.append(response(302, b"", b"Location: https://other.example/"))
    with pytest.raises(ExternalRequestError):
        await transport.newsletter_by_invite(_TOKEN, "a" * 24)
    assert wire.resolutions == [("gate.whapi.cloud", 443)]
