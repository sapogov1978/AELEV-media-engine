from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import SecretStr
from test_whatsapp_account import reply

from aelev_media_engine.adapters.whatsapp import transport
from aelev_media_engine.adapters.whatsapp.account import WhatsAppAccount
from aelev_media_engine.adapters.whatsapp.publisher import WhatsAppPublisher
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.publication.control_transport import ControlDeliveryRequest
from aelev_media_engine.security.egress import ExternalRequestError

_CODE = "a" * 24
_URL = "https://whatsapp.com/channel/" + _CODE


@pytest.fixture
def publisher() -> tuple[WhatsAppPublisher, ControlDeliveryRequest]:
    account = WhatsAppAccount(uuid4(), _URL, _CODE)
    vault = MagicMock(resolve=AsyncMock(return_value=SecretStr(str(uuid4()))))
    req = ControlDeliveryRequest(
        uuid4(), uuid4(), _URL, Language.RU, account.credential_ref, None, "Пост"
    )
    return WhatsAppPublisher(MagicMock(), [account], vault=vault), req


@pytest.mark.parametrize(
    "overrides,expected",
    [
        ({}, "published"),
        ({"id": str(uuid4())}, "unknown"),
        ({"channel_id": "B" * 24}, "unknown"),
        ({"message_id": None}, "unknown"),
        ({"status": "unknown"}, "unknown"),
    ],
)
async def test_unknown_response_resolved_by_attempt(publisher, monkeypatch, overrides, expected):
    adapter, req = publisher
    gateway = AsyncMock(
        side_effect=[
            ExternalRequestError("timeout"),
            reply(
                {
                    "id": str(req.attempt_id),
                    "channel_id": _CODE,
                    "message_id": "wa-post-id",
                    "status": "published",
                    **overrides,
                }
            ),
        ]
    )
    monkeypatch.setattr(transport, "request", gateway)
    observation = await adapter.publish(req)
    assert observation.state == "unknown"
    result = await adapter.lookup(req, observation.provider_reference)
    assert result.state == expected
    assert result.provider_post_id == ("wa-post-id" if expected == "published" else None)
    assert len(gateway.await_args_list) == 2
    assert gateway.await_args_list[0].args[2]["request_id"] == str(req.attempt_id)
    assert (
        gateway.await_args_list[1].args[1].startswith("/v1/messages/" + str(req.attempt_id) + "?")
    )


@pytest.mark.parametrize(
    "data,status,reason",
    [
        ({"status": "absent", "reason": "permission"}, 403, "permission"),
        ({"status": "absent", "reason": "invalid_post"}, 413, "invalid_post"),
        ({}, 502, None),
        ({"status": "unknown", "reason": "authentication"}, 401, None),
    ],
)
async def test_only_explicit_refusal_enables_retry(publisher, monkeypatch, data, status, reason):
    adapter, req = publisher
    monkeypatch.setattr(transport, "request", AsyncMock(return_value=reply(data, status)))
    result = await adapter.publish(req)
    assert result.state == ("absent" if reason else "unknown")
    assert result.rejection == reason


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org",
        "https://app:pass@example.org",
        "https://host.invalid#private",
        "file:///var/run/socket",
    ],
)
def test_gateway_credential_never_sent_to_invalid_origin(monkeypatch, url):
    monkeypatch.setenv("AELEV_MEDIA_WHATSAPP_WEB_URL", url)
    monkeypatch.setenv("AELEV_MEDIA_WHATSAPP_WEB_SECRET", "A" * 48)
    with pytest.raises(ExternalRequestError):
        transport.gateway_config()


async def test_browser_transport_on_private_network(monkeypatch, tmp_path):
    import asyncio

    requests = []

    async def handle(reader, writer):
        requests.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Content-Length: 2\r\nConnection: close\r\n\r\n{}"
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    device = SecretStr(str(uuid4()))
    secret = "S" * 44
    secret_file = tmp_path / "secret"
    secret_file.write_text(secret + "\n")
    monkeypatch.delenv("AELEV_MEDIA_WHATSAPP_WEB_SECRET", raising=False)
    monkeypatch.setenv("AELEV_MEDIA_WHATSAPP_WEB_SECRET_FILE", str(secret_file))
    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setenv("AELEV_MEDIA_WHATSAPP_WEB_URL", f"http://127.0.0.1:{port}")
        response = await transport.session_status(device)
    assert response.body == b"{}"
    [request] = requests
    assert request.startswith(b"GET /v1/session HTTP/1.1")
    fields = request.split(b"\r\n")
    assert ("authorization: Bearer " + secret).encode() in fields
    assert ("x-whatsapp-session: " + device.get_secret_value()).encode() in fields
