from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import SecretStr

from aelev_media_engine.adapters.whatsapp.account import WhatsAppAccount, canonical_channel_url
from aelev_media_engine.adapters.whatsapp.formatting import preview_format, render_publication
from aelev_media_engine.adapters.whatsapp.publisher import WhatsAppPublisher
from aelev_media_engine.adapters.whatsapp.transport import RunResult, WhatsAppClientError
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.editorial.image_api import DraftImageView
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.security.credentials import CredentialVault

_CHANNEL = "https://whatsapp.com/channel/0029VbExampleSynthetic001"
_REFERENCE = "3EB01234567890ABCDEFA1:101"


def _post(account: WhatsAppAccount) -> AutomaticDeliveryRequest:
    return AutomaticDeliveryRequest(
        attempt_id=uuid4(),
        route_id=uuid4(),
        destination_id=uuid4(),
        language=Language("ru"),
        credential_ref=str(account.credential_id),
        destination_url=account.channel_url,
        title="Проверка",
        text="Сигнал 🧪",
        source_url="https://example.org/update",
        source_attribution="link",
        tags=("#Engineering", "#Validation"),
    )


def test_channel_and_format_use_exact_destination_and_utf16_length() -> None:
    assert canonical_channel_url(_CHANNEL + "/?utm_source=test") == _CHANNEL
    for address in (
        _CHANNEL.replace("whatsapp.com", "whatsapp.com.example.org"),
        _CHANNEL.replace("whatsapp.com", "chat.whatsapp.com"),
        _CHANNEL.replace("whatsapp.com", "whatsapp.com@invalid.example"),
        _CHANNEL + "/1",
    ):
        with pytest.raises(ValueError):
            canonical_channel_url(address)
    account = WhatsAppAccount(uuid4(), _CHANNEL, "12000001@newsletter")
    post = _post(account)
    preview = preview_format(post)
    assert preview.text == (
        "*Проверка*\n\nСигнал 🧪\n\nhttps://example.org/update\n\n#Engineering #Validation"
    )
    assert preview.used == len(preview.text) + 1
    assert render_publication(post) == preview.text
    attachment = DraftImageView(
        id=uuid4(), media_type="image/png", size=1, sha256="0" * 64, url="/test"
    )
    caption = replace(post, image=attachment, title=None, source_url=None, tags=())
    assert len(render_publication(replace(caption, text="a" * 1024))) == 1024
    with pytest.raises(ValueError):
        render_publication(replace(caption, text="a" * 1023 + "🧪"))


@pytest.mark.asyncio
async def test_publish_and_lookup_use_same_attempt_without_retrying_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(database_url=SecretStr("postgresql://unused:unused@127.0.0.1:1/unused"))
    engine = create_engine(settings)
    try:
        account = WhatsAppAccount(uuid4(), _CHANNEL, "12000001@newsletter")
        publisher = WhatsAppPublisher(
            account, CredentialVault({"test": b"t" * 32}, "test"), create_sessions(engine), None
        )
        post = _post(account)
        uncertain = replace(post, attempt_id=uuid4())
        denied = replace(post, attempt_id=uuid4())
        timestamp = datetime(2026, 12, 11, tzinfo=UTC)
        commands = AsyncMock(
            side_effect=(
                RunResult(state="accepted", reference=_REFERENCE),
                RunResult(
                    state="published", reference=_REFERENCE, post_id="101", published_at=timestamp
                ),
                WhatsAppClientError("send_unconfirmed"),
                RunResult(state="unknown"),
                RunResult(state="refused", reason="not_channel_admin"),
            )
        )
        monkeypatch.setattr(publisher, "_commands", commands)

        assert (
            await publisher.publish(replace(post, credential_ref=str(uuid4())))
        ).state == "unknown"
        accepted = await publisher.publish(post)
        assert accepted.state == "accepted"
        assert accepted.provider_reference == f"whatsapp:v1:{post.attempt_id}:{_REFERENCE}"
        assert (
            await publisher.lookup(post, f"whatsapp:v1:{uuid4()}:{_REFERENCE}")
        ).state == "unknown"
        verified = await publisher.lookup(post, accepted.provider_reference)
        assert (verified.state, verified.provider_post_id, verified.published_at) == (
            "published",
            "101",
            timestamp,
        )
        assert (await publisher.publish(uncertain)).state == "unknown"
        assert (await publisher.lookup(uncertain, None)).state == "unknown"
        rejected = await publisher.publish(denied)
        assert (rejected.state, rejected.rejection) == ("absent", "permission")
        payloads = [call.args[0] for call in commands.await_args_list]
        assert [payload.operation for payload in payloads] == [
            "publish",
            "lookup",
            "publish",
            "lookup",
            "publish",
        ]
        assert [payload.attempt_id for payload in payloads] == [
            post.attempt_id,
            post.attempt_id,
            uncertain.attempt_id,
            uncertain.attempt_id,
            denied.attempt_id,
        ]
        for payload in payloads:
            assert payload.channel_id == account.channel_id
            assert payload.text == preview_format(post).text
        assert payloads[1].reference == _REFERENCE
        lookup = AsyncMock(
            return_value=RunResult(
                state="published", reference=_REFERENCE, post_id="101", published_at=timestamp
            )
        )
        monkeypatch.setattr(publisher, "_commands", lookup)
        for number, state in (("101", "published"), ("9999", "unknown")):
            result = await publisher.verify_publication_url(
                post, f"{_CHANNEL}/{number}", reserved_at=timestamp
            )
            assert result.state == state
            payload = lookup.await_args_list[-1].args[0]
            assert payload.post_id == number and payload.reference is None
            assert payload.operation == "lookup" and payload.attempt_id == post.attempt_id
    finally:
        await engine.dispose()
