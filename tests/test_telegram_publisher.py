import json
from base64 import b64encode
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_editorial_images import ImageStorageFixture, _png
from test_publication_targets import _approve_texts, _confirm, _new_draft, _platform, _register
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.adapters.telegram import publisher as telegram_publisher
from aelev_media_engine.adapters.telegram.post import TelegramPublicPost
from aelev_media_engine.adapters.telegram.publisher import TelegramAccount, TelegramPublisher
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.image_api import image_view
from aelev_media_engine.editorial.image_storage import ImageStorageUnavailable
from aelev_media_engine.editorial.models import DraftImage, Language
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.automatic_worker import AUTOMATIC_DELIVERY_KIND
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.control_transport import ControlDeliveryRequest
from aelev_media_engine.publication.control_worker import CONTROL_DELIVERY_KIND
from aelev_media_engine.security.credentials import CredentialVault
from aelev_media_engine.security.egress import ExternalResponse

_CHANNEL = "https://t.me/aelev_channel"
_CHAT = {"id": -1001234567890, "type": "channel", "username": "AELEV_channel"}
_SECONDS = int(datetime(2026, 12, 4, 12, tzinfo=UTC).timestamp())
_TOKEN = SecretStr("12345:synthetic_only_token")


@pytest.fixture
def request_to_channel() -> ControlDeliveryRequest:
    return ControlDeliveryRequest(
        uuid4(), uuid4(), _CHANNEL, Language.RU, str(uuid4()), "Заголовок", "Текст"
    )


@pytest.mark.parametrize("can_post", [True, False])
async def test_telegram_setup_resolves_the_id_and_checks_publishing_rights(
    monkeypatch: pytest.MonkeyPatch, can_post: bool
) -> None:
    api = AsyncMock(
        side_effect=[
            _CHAT,
            {"id": 22, "is_bot": True},
            {"status": "administrator", "can_post_messages": can_post},
        ]
    )
    monkeypatch.setattr(telegram_publisher, "call_telegram_bot", api)
    if can_post:
        assert await telegram_publisher.discover_telegram_channel(_CHANNEL, _TOKEN) == _CHAT["id"]
    else:
        with pytest.raises(ValueError, match="правом публиковать"):
            await telegram_publisher.discover_telegram_channel(_CHANNEL, _TOKEN)
    assert [call.args[0] for call in api.await_args_list] == ["getChat", "getMe", "getChatMember"]
    assert api.await_args_list[0].args[1] == {"chat_id": "@aelev_channel"}
    assert api.await_args_list[2].args[1] == {"chat_id": _CHAT["id"], "user_id": 22}


@pytest.mark.postgres
async def test_subscriber_count_uses_the_verified_telegram_channel(
    monkeypatch: pytest.MonkeyPatch, database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    vault = CredentialVault({"test": b"a" * 32}, "test")
    account = TelegramAccount(uuid4(), _CHANNEL, -1001234567890)
    async with database_sessions.begin() as session:
        credential_id = await vault.store(session, account.scope, _TOKEN, actor_id=None)
    publisher = TelegramPublisher(
        replace(account, credential_id=credential_id), vault, database_sessions
    )
    chat = AsyncMock(return_value=_CHAT)
    count = AsyncMock(
        return_value=ExternalResponse(
            200, "application/json", {}, b'{"ok":true,"result":23}', "https://api.telegram.org"
        )
    )
    monkeypatch.setattr(telegram_publisher, "call_telegram_bot", chat)
    monkeypatch.setattr(telegram_publisher, "request_telegram_bot", count)
    assert await publisher.read_subscribers() == 23
    assert count.await_args is not None
    method, body = count.await_args.args
    assert method == "getChatMemberCount" and json.loads(body) == {"chat_id": account.chat_id}
    chat.return_value = {**_CHAT, "id": account.chat_id - 1}
    assert await publisher.read_subscribers() is None
    assert count.await_count == 1


@pytest.mark.postgres
async def test_telegram_receipt_requires_an_independent_read_in_the_same_channel(
    monkeypatch: pytest.MonkeyPatch,
    database_sessions: async_sessionmaker[AsyncSession],
    request_to_channel: ControlDeliveryRequest,
) -> None:
    vault = CredentialVault({"test": b"a" * 32}, "test")
    account = TelegramAccount(uuid4(), _CHANNEL, -1001234567890)
    async with database_sessions.begin() as session:
        ref = await vault.store(session, account.scope, _TOKEN, actor_id=None)
    title = "🔬 & <AELEV>"
    request = replace(request_to_channel, credential_ref=str(ref), title=title)
    adapter = TelegramPublisher(replace(account, credential_id=ref), vault, database_sessions)
    text = f"{title}\n\nТекст"
    entities = [{"type": "bold", "offset": 0, "length": 12}]
    api = AsyncMock(
        side_effect=[
            _CHAT,
            {
                "text": text,
                "entities": entities,
                "message_id": 91,
                "date": _SECONDS,
                "chat": _CHAT,
            },
            _CHAT,
            _CHAT,
        ]
    )
    reader = AsyncMock(
        side_effect=[
            TelegramPublicPost(text + ".", datetime.fromtimestamp(_SECONDS, UTC)),
            TelegramPublicPost(text, datetime.fromtimestamp(_SECONDS, UTC), bold_title=title),
        ]
    )
    monkeypatch.setattr(telegram_publisher, "call_telegram_bot", api)
    monkeypatch.setattr(telegram_publisher, "read_telegram_post", reader)
    assert (
        await adapter.publish(replace(request, destination_url="https://t.me/other_channel"))
    ).state == "unknown"
    api.assert_not_awaited()
    accepted = await adapter.publish(request)
    assert accepted.state == "accepted" and accepted.provider_reference is not None
    assert accepted.provider_post_id is None
    assert api.await_args_list[1].args == (
        "sendMessage",
        {
            "chat_id": _CHAT["id"],
            "text": text,
            "entities": entities,
            "link_preview_options": {"is_disabled": True},
        },
    )
    assert api.await_args_list[1].kwargs["attempt_id"] == request.attempt_id
    assert (
        await adapter.lookup(replace(request, attempt_id=uuid4()), accepted.provider_reference)
    ).state == "unknown"
    assert (await adapter.lookup(request, accepted.provider_reference)).state == "unknown"
    confirmed = await adapter.lookup(request, accepted.provider_reference)
    assert (
        confirmed.state == "published"
        and confirmed.provider_reference == accepted.provider_reference
    )
    assert confirmed.provider_post_id == "91"
    assert [call.args[0] for call in api.await_args_list] == [
        "getChat",
        "sendMessage",
        "getChat",
        "getChat",
    ]
    assert [call.args for call in reader.await_args_list] == [("aelev_channel", 91)] * 2


@pytest.mark.postgres
async def test_telegram_checks_the_editor_link_without_sending_again(
    monkeypatch: pytest.MonkeyPatch, database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    vault = CredentialVault({"test": b"a" * 32}, "test")
    channel = TelegramAccount(uuid4(), _CHANNEL, -1001234567890)
    async with database_sessions.begin() as session:
        ref = await vault.store(session, channel.scope, _TOKEN, actor_id=None)
    request = AutomaticDeliveryRequest(
        uuid4(),
        uuid4(),
        uuid4(),
        _CHANNEL,
        Language.RU,
        str(ref),
        "Новости",
        "Текст",
        source_url="https://example.test/changes",
        editorial_tag="AELEV-development",
    )
    adapter = TelegramPublisher(replace(channel, credential_id=ref), vault, database_sessions)
    assert adapter.supports_content(request)
    assert not adapter.supports_content(replace(request, source_attribution="forward"))
    instant = datetime.fromtimestamp(_SECONDS, UTC)
    text = "Новости\n\nТекст\n\nhttps://example.test/changes\n\nAELEV-development"
    api = AsyncMock(side_effect=[_CHAT] * 3)
    reader = AsyncMock(
        side_effect=[
            TelegramPublicPost(text, instant - timedelta(seconds=1)),
            TelegramPublicPost(text, instant + timedelta(seconds=61)),
            TelegramPublicPost(text, instant),
        ]
    )
    monkeypatch.setattr(telegram_publisher, "call_telegram_bot", api)
    monkeypatch.setattr(telegram_publisher, "read_telegram_post", reader)
    bad_link = await adapter.verify_publication_url(
        request, "https://t.me/different/91", reserved_at=instant
    )
    assert bad_link.state == "unknown"
    api.assert_not_awaited()
    for expected in ("unknown", "unknown", "published"):
        result = await adapter.verify_publication_url(
            request, f"{_CHANNEL}/91", reserved_at=instant
        )
        assert result.state == expected
    assert [call.args[0] for call in api.await_args_list] == ["getChat"] * 3


@pytest.mark.parametrize(
    ("size", "storage_available", "reason"),
    [
        ((100, 1), True, "invalid_post"),
        ((9501, 500), True, "invalid_post"),
        (None, True, "invalid_post"),
        ((2, 2), False, "temporary_failure"),
    ],
    ids=["aspect-ratio", "dimensions", "invalid-file", "storage-offline"],
)
async def test_photo_refusal_before_sending(
    monkeypatch: pytest.MonkeyPatch,
    size: tuple[int, int] | None,
    storage_available: bool,
    reason: str,
) -> None:
    content = _png("blue", size=size) if size is not None else b"invalid image"
    attachment = DraftImage(
        id=uuid4(),
        draft_id=uuid4(),
        media_type="image/png",
        size=len(content),
        sha256=sha256(content).hexdigest(),
    )
    sessions = MagicMock()
    sessions.return_value.__aenter__.return_value.get.return_value = attachment
    account = TelegramAccount(uuid4(), _CHANNEL, -1001234567890)
    storage = AsyncMock()
    storage.get.return_value = content
    if not storage_available:
        storage.get.side_effect = ImageStorageUnavailable()
    adapter = TelegramPublisher(account, MagicMock(), sessions, storage)
    monkeypatch.setattr(adapter, "_verified_credential", AsyncMock())
    send = AsyncMock()
    monkeypatch.setattr(adapter, "_call", send)
    request = AutomaticDeliveryRequest(
        uuid4(),
        uuid4(),
        uuid4(),
        _CHANNEL,
        Language.RU,
        str(account.credential_id),
        "Фото",
        "Текст",
        image=image_view(attachment),
    )

    result = await adapter.publish(request)

    assert result.state == "absent"
    assert result.rejection == reason
    send.assert_not_awaited()


@pytest.mark.postgres
async def test_qualified_telegram_route_publishes_and_checks_an_image_with_a_link(
    monkeypatch: pytest.MonkeyPatch,
    migrated_schema: Settings,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    key = b"a" * 32
    vault = CredentialVault({"test": key}, "test")
    account = TelegramAccount(uuid4(), _CHANNEL, -1001234567890)
    async with database_sessions.begin() as session:
        credential_id = await vault.store(session, account.scope, _TOKEN)
    account = replace(account, credential_id=credential_id)
    monkeypatch.setenv(
        "AELEV_MEDIA_CREDENTIAL_KEYS_JSON", json.dumps({"test": b64encode(key).decode()})
    )
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY", "test")
    monkeypatch.setenv(
        "AELEV_MEDIA_TELEGRAM_CHANNELS_JSON", json.dumps([asdict(account)], default=str)
    )
    date = int(utc_now().timestamp())
    text = "Контрольная публикация тестового канала."
    api = AsyncMock(
        side_effect=[_CHAT, {"text": text, "message_id": 123, "date": date, "chat": _CHAT}, _CHAT]
    )
    proof = AsyncMock(return_value=TelegramPublicPost(text, datetime.fromtimestamp(date, UTC)))
    monkeypatch.setattr(telegram_publisher, "call_telegram_bot", api)
    monkeypatch.setattr(telegram_publisher, "read_telegram_post", proof)
    storage = ImageStorageFixture()
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        inbound_settings=InboundSettings(tick_secret=SecretStr(_TICK_SECRET), tick_max_jobs=1),
        image_storage=storage,
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        data = _platform("Тестовый Telegram", "telegram")
        for target in data["destinations"]:
            if target["language"] == "ru":
                target["url"] = _CHANNEL
            else:
                target["enabled"] = False
                del target["url"]
        platform = await _register(client, data)
        target_id = next(
            item["id"] for item in platform["destinations"] if item["language"] == "ru"
        )
        async with database_sessions.begin() as session:
            route = await propose_control_route(
                session,
                UUID(target_id),
                adapter_key="telegram",
                credential_ref=str(credential_id),
                now=utc_now(),
                expected_destination_url=_CHANNEL,
            )
        path = f"/api/v1/channels/control-routes/{route.id}"
        before = (await client.get(path)).json()
        assert before["qualified_at"] is None
        api.assert_not_awaited()
        approved = await client.post(
            path + "/approvals",
            headers=csrf(client),
            json={
                "expected_route_token": before["route_token"],
                "text": text,
                "scheduled_at": (utc_now() - timedelta(seconds=1)).isoformat(),
            },
        )
        assert approved.status_code == 200, approved.text
        approval_path = path + f"/approvals/{approved.json()['id']}"
        await _tick(client)
        assert (await client.get(approval_path)).json()["attempt_state"] == "accepted"
        assert (await client.get(path)).json()["qualified_at"] is None
        proof.assert_not_awaited()
        async with database_sessions.begin() as session:
            await session.execute(
                update(Job)
                .where(Job.kind == CONTROL_DELIVERY_KIND)
                .values(available_at=utc_now() - timedelta(seconds=1))
            )
        await _tick(client)
        await _tick(client)
        assert (await client.get(approval_path)).json()["attempt_state"] == "published"
        assert (await client.get(path)).json()["qualified_at"] is not None
        assert [call.args[0] for call in api.await_args_list] == [
            "getChat",
            "sendMessage",
            "getChat",
        ]
        proof.assert_awaited_once_with("aelev_channel", 123)

        caption = "Фото для редакции.\n\nhttps://public.example/news"
        draft_id = await _new_draft(client, caption)
        draft_path = f"/api/v1/content/{draft_id}"
        metadata = (await client.get(draft_path)).json()
        photo = _png("navy", size=(640, 360))
        attached = await client.put(
            draft_path + "/image",
            headers=csrf(client),
            params={"version": metadata["version"]},
            files={"image": ("fixture.png", photo, "image/png")},
        )
        assert attached.status_code == 200, attached.text
        tags = ["#SignalDetection", "#Experimentation", "#Validation"]
        tagged = await client.put(
            draft_path + "/tags",
            headers=csrf(client),
            json={"version": attached.json()["version"], "tags": tags},
        )
        assert tagged.status_code == 200, tagged.text
        await _approve_texts(client, database_sessions, draft_id)
        preview_path = f"/api/v1/approvals/{draft_id}"
        preview = (await client.get(preview_path)).json()
        assert preview["tags"] == tags
        assert [item["route_id"] for item in preview["available_automatic_routes"]] == [
            str(route.id)
        ]
        chosen = await client.put(
            preview_path + "/destinations",
            headers=csrf(client),
            json={
                "expected_version": preview["selection_version"],
                "platform_names": [platform["name"]],
                "automatic_routes": {target_id: str(route.id)},
            },
        )
        assert chosen.status_code == 200, chosen.text
        decision = await _confirm(client, draft_id, chosen.json()["preview_token"])
        distribution = f"/api/v1/distribution/{draft_id}"
        scheduled = await client.put(
            distribution + "/schedule",
            headers=csrf(client),
            json={
                "approval_id": decision["id"],
                "scheduled_at": (utc_now() - timedelta(seconds=1)).isoformat(),
            },
        )
        assert scheduled.status_code == 200, scheduled.text
        title = "Заголовок"
        caption_without_tags = f"{title}\n\n{caption}"
        caption = f"{caption_without_tags}\n\n{' '.join(tags)}"
        caption_entities = [{"type": "bold", "offset": 0, "length": 9}]
        api.reset_mock()
        api.side_effect = [
            _CHAT,
            {
                "caption": caption,
                "caption_entities": caption_entities,
                "photo": [{"file_unique_id": "fixture"}],
                "message_id": 124,
                "date": date,
                "chat": _CHAT,
            },
            _CHAT,
            _CHAT,
            _CHAT,
        ]
        proof.reset_mock()
        proof.side_effect = [
            TelegramPublicPost(caption, datetime.fromtimestamp(date, UTC)),
            TelegramPublicPost(
                caption_without_tags,
                datetime.fromtimestamp(date, UTC),
                has_photo=True,
                bold_title=title,
            ),
            TelegramPublicPost(
                caption, datetime.fromtimestamp(date, UTC), has_photo=True, bold_title=title
            ),
        ]
        status_path = distribution + "/automatic"
        for expected in ("accepted", "unknown", "unknown", "published"):
            await _tick(client)
            status = (await client.get(status_path)).json()
            assert status[0]["attempt_state"] == expected
            async with database_sessions.begin() as session:
                await session.execute(
                    update(Job)
                    .where(Job.kind == AUTOMATIC_DELIVERY_KIND)
                    .values(available_at=utc_now() - timedelta(seconds=1))
                )
        assert [call.args[0] for call in api.await_args_list] == [
            "getChat",
            "sendPhoto",
            "getChat",
            "getChat",
            "getChat",
        ]
        send = api.await_args_list[1]
        assert send.args[1] == {
            "chat_id": _CHAT["id"],
            "caption": caption,
            "caption_entities": caption_entities,
        }
        assert send.kwargs["photo"].content == photo
        assert [call.args for call in proof.await_args_list] == [("aelev_channel", 124)] * 3
