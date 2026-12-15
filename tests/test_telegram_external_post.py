import json
from base64 import b64encode
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from html import escape
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import update
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_editorial_images import ImageStorageFixture, _png, _upload
from test_publication_targets import Sessions, _approve_texts, _confirm, _platform, _register
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login
from test_telegram_post import _reply, _widget
from test_telegram_publisher import _CHANNEL, _CHAT, _TOKEN

from aelev_media_engine.adapters.telegram import post as telegram_post
from aelev_media_engine.adapters.telegram import publisher as telegram_publisher
from aelev_media_engine.adapters.telegram.publisher import TelegramAccount
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.automatic_worker import AUTOMATIC_DELIVERY_KIND
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.control_worker import CONTROL_DELIVERY_KIND
from aelev_media_engine.security.credentials import CredentialVault
from aelev_media_engine.security.egress import ExternalResponse
from aelev_media_engine.source_adapters.telegram import source_photo as original_photo

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("original", ["text", "photo", "wrong-post"])
@pytest.mark.usefixtures("daily_backup_done")
async def test_external_telegram_release_sends_one_post_with_its_approved_original(
    monkeypatch: pytest.MonkeyPatch,
    migrated_schema: Settings,
    database_sessions: Sessions,
    original: str,
) -> None:
    key = b"e" * 32
    vault = CredentialVault({"test": key}, "test")
    chat_id = _CHAT["id"]
    assert isinstance(chat_id, int)
    account = TelegramAccount(uuid4(), _CHANNEL, chat_id)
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
    control_text = "Контроль маршрута."
    bot = AsyncMock(
        side_effect=[
            _CHAT,
            {"text": control_text, "message_id": 51, "date": date, "chat": _CHAT},
            _CHAT,
        ]
    )
    proof = AsyncMock()
    monkeypatch.setattr(telegram_publisher, "call_telegram_bot", bot)
    monkeypatch.setattr(telegram_post, "request_external", proof)

    def widget(message_id: int, rendered_text: str, *, has_photo: bool = False) -> None:
        url = f"{_CHANNEL}/{message_id}"
        proof.return_value = _reply(
            _widget(
                rendered_text,
                data_post=f"aelev_channel/{message_id}",
                data_post_id=str(message_id),
                date=datetime.fromtimestamp(date, UTC).isoformat(),
                permalink=url,
                views=(
                    '<div class="tgme_widget_message_info">'
                    '<span class="tgme_widget_message_views">2</span>'
                    "</div>"
                ),
                additional=(
                    f'<a class="tgme_widget_message_photo_wrap" href="{url}"></a>'
                    if has_photo
                    else ""
                ),
            ),
            url=f"{url}?embed=1",
        )

    async def make_job_due(kind: str) -> None:
        async with database_sessions.begin() as session:
            await session.execute(
                update(Job)
                .where(Job.kind == kind)
                .values(available_at=utc_now() - timedelta(seconds=1))
            )

    source = "https://t.me/example_market_news/219"
    visible_source = "https://t.me/Example_Market_News/219"
    cdn_url = "https://cdn4.telesco.pe/file/example_photo"
    photo = _png("blue")
    wrong_post = original == "wrong-post"
    with_photo = original != "text"
    source_requests: list[str] = []

    async def fetch_original(_scope: object, url: str, **_options: object) -> ExternalResponse:
        source_requests.append(url)
        if url == f"{source}?embed=1":
            post_id = 220 if wrong_post else 219
            photo_markup = (
                f'<a class="tgme_widget_message_photo_wrap" href="{visible_source}" '
                f"""style="background-image:url('{cdn_url}')"></a>"""
                if with_photo
                else ""
            )
            return _reply(
                _widget(data_post=f"example_market_news/{post_id}", additional=photo_markup),
                url=url,
            )
        assert url == cdn_url
        return ExternalResponse(200, "image/png", {}, photo, url)

    storage = ImageStorageFixture()
    monkeypatch.setattr(original_photo, "request_external", fetch_original)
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
        for destination in data["destinations"]:
            if destination["language"] == "ru":
                destination["url"] = _CHANNEL
            else:
                destination["enabled"] = False
                del destination["url"]
        platform = await _register(client, data)
        target_id = next(
            target["id"] for target in platform["destinations"] if target["language"] == "ru"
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
        route_path = f"/api/v1/channels/control-routes/{route.id}"
        preview = (await client.get(route_path)).json()
        approved = await client.post(
            route_path + "/approvals",
            headers=csrf(client),
            json={
                "expected_route_token": preview["route_token"],
                "text": control_text,
                "scheduled_at": (utc_now() - timedelta(seconds=1)).isoformat(),
            },
        )
        assert approved.status_code == 200, approved.text
        widget(51, control_text)
        await _tick(client)
        await make_job_due(CONTROL_DELIVERY_KIND)
        await _tick(client)
        assert (await client.get(route_path)).json()["qualified_at"] is not None
        bot.reset_mock()
        proof.reset_mock()

        title = "Ликвидность & сигнал"
        comment = "Сопоставим выводы автора с нашими наблюдениями."
        tags = ["#MarketIntelligence", "#SignalDetection"]
        created = await client.post(
            "/api/v1/content/external",
            headers=csrf(client),
            json={
                "language": "ru",
                "material_language": "en",
                "title": title,
                "text": comment,
                "url": source,
                "published_at": (utc_now() - timedelta(minutes=10)).isoformat(),
            },
        )
        assert created.status_code == 201, created.text
        draft_id = created.json()["id"]
        draft = created.json()
        if wrong_post:
            assert source_requests == [f"{source}?embed=1"]
            assert draft["image"] is None
            assert storage.puts == 0
            wrong_post = False
            retry_url = f"/api/v1/content/{draft_id}/image/original?version={draft['version']}"
            retry = await client.post(retry_url, headers=csrf(client))
            assert retry.status_code == 200, retry.text
            assert (await client.post(retry_url, headers=csrf(client))).json() == retry.json()
            draft.update(retry.json())
        if with_photo:
            assert source_requests[-2:] == [f"{source}?embed=1", cdn_url]
            assert storage.puts == 1
            assert draft["image"]["sha256"] == sha256(photo).hexdigest()
            assert (await client.get(draft["image"]["url"])).content == photo
        else:
            assert source_requests == [f"{source}?embed=1"]
            assert draft["image"] is None
            retry = await _upload(
                client, f"/api/v1/content/{draft_id}", csrf(client), photo, draft["version"]
            )
            assert retry.status_code == 200, retry.text
            draft.update(retry.json())
            with_photo = True
        selected = await client.put(
            f"/api/v1/content/{draft_id}/tags",
            headers=csrf(client),
            json={"version": draft["version"], "tags": tags},
        )
        assert selected.status_code == 200, selected.text
        await _approve_texts(client, database_sessions, draft_id)
        approval_path = f"/api/v1/approvals/{draft_id}"
        selection = await client.put(
            approval_path + "/destinations",
            headers=csrf(client),
            json={
                "expected_version": 0,
                "platform_names": [platform["name"]],
                "automatic_routes": {target_id: str(route.id)},
            },
        )
        assert selection.status_code == 200, selection.text
        preview = selection.json()
        assert preview["source"] == {"url": source, "attribution": "link"}
        assert preview["tags"] == tags and preview["languages"]["ru"]["title"] == title
        assert preview["image"] == draft["image"]
        approval = await _confirm(client, draft_id, preview["preview_token"])
        distribution = f"/api/v1/distribution/{draft_id}"
        scheduled = await client.put(
            distribution + "/schedule", headers=csrf(client), json={"approval_id": approval["id"]}
        )
        assert scheduled.status_code == 200, scheduled.text
        expected_text = f"{title}\n\n{comment}\n\n{source}\n\n{' '.join(tags)}"
        entities = [{"type": "bold", "offset": 0, "length": len(title)}]
        payload: dict[str, object] = (
            {"caption": expected_text, "caption_entities": entities}
            if with_photo
            else {"text": expected_text, "entities": entities}
        )
        result = dict(payload, message_id=52, date=date, chat=_CHAT)
        if with_photo:
            result["photo"] = [{"file_unique_id": "fixture"}]
        else:
            payload["link_preview_options"] = {"is_disabled": True}
        bot.side_effect = [_CHAT, result, _CHAT]
        widget(
            52,
            f"<b>{escape(title)}</b><br><br>{escape(comment)}<br><br>"
            f'<a href="{source}">{source}</a><br><br>{" ".join(tags)}',
            has_photo=with_photo,
        )
        current = (await client.get(approval_path)).json()
        urgent = await client.post(
            approval_path + "/urgent",
            headers=csrf(client),
            json={"expected_preview_token": current["preview_token"]},
        )
        assert urgent.status_code == 200, urgent.text
        statuses = (await client.get(distribution + "/automatic")).json()
        assert len(statuses) == 1 and statuses[0]["attempt_state"] == "accepted"
        await make_job_due(AUTOMATIC_DELIVERY_KIND)
        await _tick(client)
        await _tick(client)
        statuses = (await client.get(distribution + "/automatic")).json()
        assert len(statuses) == 1 and statuses[0]["attempt_state"] == "published"
        assert statuses[0]["send_number"] == 1
        assert [call.args[0] for call in bot.await_args_list] == [
            "getChat",
            "sendPhoto" if with_photo else "sendMessage",
            "getChat",
        ]
        send = bot.await_args_list[1]
        assert send.args[1] == {"chat_id": chat_id, **payload}
        if with_photo:
            assert send.kwargs["photo"].content == photo
        assert [call.args[1] for call in proof.await_args_list] == [f"{_CHANNEL}/52?embed=1"] * 2

        history = await client.get("/api/v1/analytics/publications")
        assert history.status_code == 200, history.text
        [publication] = history.json()
        assert publication["provider_post_id"] == "52"
        snapshots = await client.get(
            f"/api/v1/analytics/publications/{publication['attempt_id']}/snapshots"
        )
        assert snapshots.status_code == 200, snapshots.text
        [snapshot] = snapshots.json()
        assert snapshot["source"] == "telegram.public_post"
        assert snapshot["metrics"]["views"]["value"] == 2
        assert snapshot["metrics"]["reach"]["value"] is None
        assert snapshot["metrics"]["clicks"]["value"] is None
        report = await client.get("/api/v1/analytics/reports?group_by=platform")
        assert report.status_code == 200, report.text
        [group] = report.json()["groups"]
        [total] = group["metrics"]["views"]["totals"]
        assert total["value"] == 2 and total["deliveries"] == 1
        assert group["ctr"] == []
