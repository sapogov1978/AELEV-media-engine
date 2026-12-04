import json
from base64 import b64encode
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from html import escape
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import update
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_publication_targets import Sessions, _approve_texts, _confirm, _platform, _register
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login
from test_telegram_post import _reply, _widget
from test_telegram_publisher import _CHANNEL, _CHAT, _TOKEN

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import telegram_post, telegram_publisher
from aelev_media_engine.publication.automatic_worker import AUTOMATIC_DELIVERY_KIND
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.control_worker import CONTROL_DELIVERY_KIND
from aelev_media_engine.publication.telegram_publisher import TelegramAccount
from aelev_media_engine.security.credentials import CredentialVault

pytestmark = pytest.mark.postgres


async def test_external_telegram_release_sends_one_post_with_its_approved_original(
    monkeypatch: pytest.MonkeyPatch, migrated_schema: Settings, database_sessions: Sessions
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

    def widget(message_id: int, rendered_text: str) -> None:
        url = f"{_CHANNEL}/{message_id}"
        proof.return_value = _reply(
            _widget(
                rendered_text,
                data_post=f"aelev_channel/{message_id}",
                data_post_id=str(message_id),
                date=datetime.fromtimestamp(date, UTC).isoformat(),
                permalink=url,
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

    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        inbound_settings=InboundSettings(tick_secret=SecretStr(_TICK_SECRET), tick_max_jobs=1),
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
        source = "https://t.me/example_market_news/219"
        tags = ["#MarketIntelligence", "#SignalDetection"]
        created = await client.post(
            "/api/v1/content/external",
            headers=csrf(client),
            json={
                "language": "ru",
                "title": title,
                "text": comment,
                "url": source,
                "published_at": (utc_now() - timedelta(minutes=10)).isoformat(),
            },
        )
        assert created.status_code == 201, created.text
        draft_id = created.json()["id"]
        selected = await client.put(
            f"/api/v1/content/{draft_id}/tags",
            headers=csrf(client),
            json={"version": created.json()["version"], "tags": tags},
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
        approval = await _confirm(client, draft_id, preview["preview_token"])
        distribution = f"/api/v1/distribution/{draft_id}"
        scheduled = await client.put(
            distribution + "/schedule", headers=csrf(client), json={"approval_id": approval["id"]}
        )
        assert scheduled.status_code == 200, scheduled.text
        expected_text = f"{title}\n\n{comment}\n\n{source}\n\n{' '.join(tags)}"
        entities = [{"type": "bold", "offset": 0, "length": len(title)}]
        bot.side_effect = [
            _CHAT,
            {
                "text": expected_text,
                "entities": entities,
                "message_id": 52,
                "date": date,
                "chat": _CHAT,
            },
            _CHAT,
        ]
        widget(
            52,
            f"<b>{escape(title)}</b><br><br>{escape(comment)}<br><br>"
            f'<a href="{source}">{source}</a><br><br>{" ".join(tags)}',
        )
        await _tick(client)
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
            "sendMessage",
            "getChat",
        ]
        assert bot.await_args_list[1].args[1] == {
            "chat_id": chat_id,
            "text": expected_text,
            "entities": entities,
            "link_preview_options": {"is_disabled": True},
        }
        assert proof.await_count == 1
        assert proof.await_args is not None
        assert proof.await_args.args[1] == f"{_CHANNEL}/52?embed=1"
