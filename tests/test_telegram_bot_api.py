import json
import logging
import ssl
from email.parser import BytesParser
from email.policy import default
from traceback import format_exception
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import httpcore
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_external_egress import PUBLIC, Wire, response
from test_external_egress import wire as wire

from aelev_media_engine.adapters.telegram.bot_api import (
    TELEGRAM_BOT_ORIGIN,
    TelegramMethod,
    call_telegram_bot,
)
from aelev_media_engine.adapters.telegram.transport import TelegramPhoto, request_telegram_bot
from aelev_media_engine.publication.control_transport import DeliveryRefused
from aelev_media_engine.security.credentials import (
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.security.egress import (
    CredentialReference,
    ExternalRequestError,
)

_SCOPE = CredentialScope("telegram", "fixture-channel", "publish")
_TOKEN = "123456789:fixture-AaBbCcDdEeFfGgHhIiJjKk"
_JSON = b"Content-Type: application/json"


@pytest.fixture
def vault() -> AsyncMock:
    result = AsyncMock(spec=CredentialVault)
    result.resolve.return_value = SecretStr(_TOKEN)
    return result


async def test_send_message_uses_bound_vault_token_only_in_pinned_https_path(
    wire: Wire, vault: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="httpcore")
    sent = {
        "message_id": 74,
        "chat": {"id": -1000000000010, "type": "channel"},
        "text": "Публикуем",
    }
    wire.responses.append(response(200, json.dumps({"ok": True, "result": sent}).encode(), _JSON))
    reference = CredentialReference(uuid4(), _SCOPE, TELEGRAM_BOT_ORIGIN, revision=b"frozen")
    result = await call_telegram_bot(
        "sendMessage",
        {"chat_id": -1000000000010, "text": "Публикуем"},
        scope=_SCOPE,
        credential=reference,
        vault=vault,
        sessions=async_sessionmaker(),
        attempt_id=uuid4(),
    )
    assert result == sent
    assert wire.resolutions == [("api.telegram.org", 443)] and wire.dials == [(PUBLIC, 443)]
    stream = wire.streams[0]
    assert stream.tls_hostname == "api.telegram.org"
    assert stream.tls_context is not None
    assert stream.tls_context.check_hostname and stream.tls_context.verify_mode == ssl.CERT_REQUIRED
    headers, body = bytes(stream.request).split(b"\r\n\r\n", maxsplit=1)
    assert headers.startswith(f"POST /bot{_TOKEN}/sendMessage HTTP/1.1\r\n".encode())
    assert headers.lower().count(_TOKEN.lower().encode()) == 1
    assert b"authorization:" not in headers.lower() and b"idempotency-key:" not in headers.lower()
    assert json.loads(body) == {"chat_id": -1000000000010, "text": "Публикуем"}
    await_args = vault.resolve.await_args
    assert await_args.args[1:] == (reference.id, _SCOPE)
    assert await_args.kwargs == {"expected_revision": b"frozen"}
    assert _TOKEN not in caplog.text


@pytest.mark.parametrize("with_title", [False, True])
async def test_send_photo_uploads_only_the_approved_caption_and_file(
    wire: Wire, vault: AsyncMock, with_title: bool
) -> None:
    from test_editorial_images import _png

    photo = TelegramPhoto("image/png", _png("navy"))
    params: dict[str, object] = {
        "chat_id": -1000000000010,
        "caption": "🔬 Тест\n\nhttps://public.example/post",
    }
    if with_title:
        params["caption_entities"] = [{"type": "bold", "offset": 0, "length": 7}]
    reference = CredentialReference(uuid4(), _SCOPE, TELEGRAM_BOT_ORIGIN)
    sent = {
        "message_id": 74,
        "caption": params["caption"],
        "photo": [{"file_unique_id": "fixture"}],
    }
    wire.responses.append(response(200, json.dumps({"ok": True, "result": sent}).encode(), _JSON))

    assert (
        await call_telegram_bot(
            "sendPhoto",
            params,
            scope=_SCOPE,
            setup_token=SecretStr(_TOKEN),
            attempt_id=uuid4(),
            photo=photo,
        )
        is None
    )
    assert not wire.streams

    result = await call_telegram_bot(
        "sendPhoto",
        params,
        scope=_SCOPE,
        credential=reference,
        vault=vault,
        sessions=async_sessionmaker(),
        attempt_id=uuid4(),
        photo=photo,
    )

    assert result == sent
    assert wire.resolutions == [("api.telegram.org", 443)] and wire.dials == [(PUBLIC, 443)]
    wire_request = bytes(wire.streams[0].request)
    first_line, mime = wire_request.split(b"\r\n", maxsplit=1)
    assert first_line == f"POST /bot{_TOKEN}/sendPhoto HTTP/1.1".encode()
    assert _TOKEN.encode() not in mime
    parts = list(BytesParser(policy=default).parsebytes(mime).iter_parts())
    expected_fields = ["chat_id", "caption"]
    if with_title:
        expected_fields.append("caption_entities")
        entities = parts[2].get_payload(decode=True)
        assert isinstance(entities, bytes)
        assert json.loads(entities) == params["caption_entities"]
    assert [part.get_param("name", header="Content-Disposition") for part in parts] == [
        *expected_fields,
        "photo",
    ]
    assert parts[0].get_payload(decode=True) == str(params["chat_id"]).encode()
    assert parts[1].get_payload(decode=True) == str(params["caption"]).encode()
    assert parts[-1].get_content_type() == "image/png"
    assert parts[-1].get_payload(decode=True) == photo.content


@pytest.mark.parametrize("method", ["getChat", "getMe", "getChatMember"])
async def test_setup_token_accepts_only_fixed_read_methods_with_redacted_response(
    wire: Wire, method: TelegramMethod
) -> None:
    wire.responses.append(
        response(
            200,
            b'{"ok":true,"result":{"id":123456789}}',
            _JSON,
            f"Link: <{TELEGRAM_BOT_ORIGIN}/bot{_TOKEN}/{method}>".encode(),
        )
    )
    result = await request_telegram_bot(method, b"{}", scope=_SCOPE, setup_token=SecretStr(_TOKEN))
    assert result.url == f"{TELEGRAM_BOT_ORIGIN}/{method}" and not result.headers
    assert _TOKEN not in repr(result)
    assert wire.streams[0].request.startswith(f"POST /bot{_TOKEN}/{method} ".encode())


async def test_transport_blocks_unsupported_method_raw_send_and_unbound_credential(
    wire: Wire, vault: AsyncMock
) -> None:
    sessions = async_sessionmaker()
    attempt_id = uuid4()
    setup_token = SecretStr(_TOKEN)
    assert (
        await call_telegram_bot(
            "sendMessage", {}, scope=_SCOPE, setup_token=setup_token, attempt_id=attempt_id
        )
        is None
    )
    assert (
        await call_telegram_bot(
            cast(TelegramMethod, "getMe/../sendMessage"), {}, scope=_SCOPE, setup_token=setup_token
        )
        is None
    )
    for reference, scope in (
        (CredentialReference(uuid4(), _SCOPE, "https://other.example"), _SCOPE),
        (
            CredentialReference(
                uuid4(), CredentialScope("telegram", "other", "publish"), TELEGRAM_BOT_ORIGIN
            ),
            _SCOPE,
        ),
        (
            CredentialReference(uuid4(), _SCOPE, TELEGRAM_BOT_ORIGIN),
            CredentialScope("telegram", _SCOPE.account, "read"),
        ),
    ):
        assert (
            await call_telegram_bot(
                "sendMessage",
                {},
                scope=scope,
                credential=reference,
                vault=vault,
                sessions=sessions,
                attempt_id=attempt_id,
            )
            is None
        )
    assert (
        await call_telegram_bot(
            "sendMessage",
            {},
            scope=_SCOPE,
            credential=CredentialReference(uuid4(), _SCOPE, TELEGRAM_BOT_ORIGIN),
            vault=vault,
            sessions=sessions,
        )
        is None
    )
    assert not wire.resolutions and not wire.dials
    vault.resolve.assert_not_awaited()


@pytest.mark.parametrize("method", ["editMessageText", "editMessageCaption", "editMessageMedia"])
async def test_publication_transport_cannot_edit_a_live_post(
    wire: Wire, vault: AsyncMock, method: str
) -> None:
    reference = CredentialReference(uuid4(), _SCOPE, TELEGRAM_BOT_ORIGIN)
    result = await call_telegram_bot(
        cast(TelegramMethod, method),
        {"chat_id": -1000000000010, "message_id": 5, "text": "Уточнение"},
        scope=_SCOPE,
        credential=reference,
        vault=vault,
        sessions=async_sessionmaker(),
        attempt_id=uuid4(),
    )
    assert result is None
    assert not wire.resolutions and not wire.dials
    vault.resolve.assert_not_awaited()


async def test_telegram_checks_dns_before_decrypting_and_blocks_revoked_token(
    wire: Wire, vault: AsyncMock
) -> None:
    ref = CredentialReference(uuid4(), _SCOPE, TELEGRAM_BOT_ORIGIN)
    sessions = async_sessionmaker()
    wire.answers.append((PUBLIC, "127.0.0.1"))
    assert (
        await call_telegram_bot(
            "getMe", {}, scope=_SCOPE, credential=ref, vault=vault, sessions=sessions
        )
        is None
    )
    vault.resolve.assert_not_awaited()
    vault.resolve.side_effect = CredentialUnavailable()
    assert (
        await call_telegram_bot(
            "getMe", {}, scope=_SCOPE, credential=ref, vault=vault, sessions=sessions
        )
        is None
    )
    vault.resolve.assert_awaited_once()
    assert not wire.dials


@pytest.mark.parametrize("suffix", ["/sendMessage", "?q=1", "%2F", "\r\nx", "У", ":b"])
async def test_telegram_rejects_non_ascii_or_path_characters(wire: Wire, suffix: str) -> None:
    assert (
        await call_telegram_bot("getMe", {}, scope=_SCOPE, setup_token=SecretStr(_TOKEN + suffix))
        is None
    )
    assert not wire.dials


async def test_redirect_and_transport_error_render_no_bot_token(
    wire: Wire, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.DEBUG, logger="httpcore")
    wire.responses.append(
        response(307, b"", f"Location: {TELEGRAM_BOT_ORIGIN}/bot{_TOKEN}/sendMessage".encode())
    )
    with pytest.raises(ExternalRequestError, match="^too_many_redirects$") as redirect:
        await request_telegram_bot("getMe", b"{}", scope=_SCOPE, setup_token=SecretStr(_TOKEN))
    assert len(wire.dials) == 1 and len(wire.streams) == 1

    async def fail_read(*args: object, **kwargs: object) -> None:
        raise httpcore.ReadError(f"fixture detail for /bot{_TOKEN}/getMe")

    monkeypatch.setattr(type(wire.streams[0]), "read", fail_read)
    wire.responses.append(response(200, b"{}", _JSON))
    with pytest.raises(ExternalRequestError, match="^network_failed$") as failed:
        await request_telegram_bot("getMe", b"{}", scope=_SCOPE, setup_token=SecretStr(_TOKEN))
    assert _TOKEN not in caplog.text
    for failure in (redirect, failed):
        assert _TOKEN not in "".join(format_exception(failure.value))


async def test_telegram_bot_requires_successful_object_and_keeps_reflected_token_private(
    wire: Wire,
) -> None:
    for status, body in (
        (401, b'{"ok":true,"result":{"id":1}}'),
        (200, b'{"ok":false,"result":{"id":1}}'),
        (200, b'{"ok":1,"result":{"id":1}}'),
        (200, b'{"ok":true,"result":[1]}'),
        (200, b'{"ok":true,"result":'),
        (200, json.dumps({"ok": True, "result": {"text": _TOKEN}}).encode()),
    ):
        wire.responses.append(response(status, body, _JSON))
        assert (
            await call_telegram_bot("getMe", {}, scope=_SCOPE, setup_token=SecretStr(_TOKEN))
            is None
        )
    assert not wire.responses


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (400, "invalid_post"),
        (401, "authentication"),
        (403, "permission"),
        (429, "rate_limited"),
        (503, None),
    ],
)
async def test_telegram_delivery_distinguishes_refusal_from_lost_response(
    wire: Wire, vault: AsyncMock, code: int, reason: str | None
) -> None:
    wire.responses.append(
        response(
            code,
            json.dumps(
                {"ok": False, "error_code": code, "parameters": {"retry_after": 7200}}
            ).encode(),
            _JSON,
        )
    )
    request = call_telegram_bot(
        "sendMessage",
        {"chat_id": -1000000000010, "text": "Текст"},
        scope=_SCOPE,
        credential=CredentialReference(uuid4(), _SCOPE, TELEGRAM_BOT_ORIGIN, b"frozen"),
        vault=vault,
        sessions=async_sessionmaker(),
        attempt_id=uuid4(),
        report_refusal=True,
    )
    if reason is None:
        assert await request is None
    else:
        with pytest.raises(DeliveryRefused) as result:
            await request
        assert result.value.reason == reason
        if code == 429:
            from datetime import UTC, datetime, timedelta

            assert result.value.retry_at is not None and result.value.retry_at > datetime.now(
                UTC
            ) + timedelta(minutes=119)
