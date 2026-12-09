import json
from base64 import b64decode
from datetime import timedelta
from hashlib import sha256
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_editorial_images import ImageStorageFixture, _png, _upload
from test_external_egress import Wire
from test_external_egress import wire as wire
from test_publication_targets import _choose, _register
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login
from test_telegram_publication_runtime import vault_settings as vault_settings

from aelev_media_engine import jobs
from aelev_media_engine.adapters.whatsapp import transport
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import automatic_worker, control_worker
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse

pytestmark = pytest.mark.postgres

_CODE = "AbCdEfGhIjKlMnOpQrStUvWx"
_CHANNEL = "120363000000000001@newsletter"
_URL = f"https://whatsapp.com/channel/{_CODE}"
_CONTROL = "Проверка канала"
_TITLE = "Новости редакции"
_TEXT = "Разбираем результаты исследования."


@pytest.mark.parametrize(
    "scenario",
    [
        "text",
        "photo",
        "lost-response",
        "http-202",
        "missing-status",
        "provider-size-limit",
        "confirmed-failure",
        "repeated-failure",
        "unrelated-failure",
        "incomplete-failure",
    ],
)
async def test_whatsapp_qualified_channel_publishes_approved_post_once(
    migrated_schema: Settings,
    vault_settings: None,
    wire: Wire,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    posts: list[dict[str, Any]] = []
    submissions: list[str] = []
    storage = ImageStorageFixture()
    token = "fixture-whapi-token"
    info = {
        "id": _CHANNEL,
        "type": "newsletter",
        "role": "admin",
        "invite_code": _CODE,
        "name": "Новости",
        "subscribers_count": 5,
    }

    async def provider(
        credential: SecretStr, path: str, payload: dict[str, object] | None = None
    ) -> ExternalResponse:
        assert credential.get_secret_value() == token
        data: dict[str, Any]
        if path in {f"/newsletters/link/{_CODE}", "/newsletters/120363000000000001%40newsletter"}:
            assert payload is None
            data = info
        elif path == "/newsletters/120363000000000001%40newsletter/messages?count=100":
            assert payload is None
            history = [{**p, "status": "sent"} for p in posts]
            if scenario == "missing-status" and len(history) == 2:
                history[-1].pop("status")
            if scenario in {
                "confirmed-failure",
                "repeated-failure",
                "unrelated-failure",
                "incomplete-failure",
            }:
                failed = history[1:] if scenario == "repeated-failure" else history[1:2]
                for item in failed:
                    item["status"] = "failed"
                    if scenario == "unrelated-failure":
                        item["text"] = {"body": "Другой пост"}
                    elif scenario == "incomplete-failure":
                        item.pop("timestamp")
            data = {"messages": history}
        else:
            assert payload is not None and payload["to"] == _CHANNEL
            submissions.append(path)
            if scenario == "provider-size-limit" and len(submissions) > 1:
                return ExternalResponse(
                    413,
                    "application/json",
                    {},
                    b'{"error":{"code":413,"message":"Request body too large"}}',
                    transport.ORIGIN + path,
                )
            message: dict[str, Any] = {
                "id": f"ABCD{len(posts):04d}",
                "from_me": True,
                "chat_id": _CHANNEL,
                "timestamp": int(utc_now().timestamp()),
                "status": "pending",
            }
            if path == "/messages/text":
                message.update(type="text", text={"body": payload["body"]})
            else:
                assert path == "/messages/image" and scenario == "photo"
                media = payload["media"]
                assert isinstance(media, str)
                content = b64decode(media.split(",", 1)[1], validate=True)
                assert [content] == list(storage.objects.values())
                message.update(
                    type="image",
                    image={
                        "caption": payload["caption"],
                        "id": "fixture-media",
                        "mime_type": "image/png",
                        "sha256": sha256(content).hexdigest(),
                    },
                )
            posts.append(message)
            if len(posts) == 2 and scenario == "lost-response":
                raise ExternalRequestError("timeout")
            data = {"sent": True, "message": message}
        return ExternalResponse(
            202 if scenario == "http-202" and payload is not None and len(posts) == 2 else 200,
            "application/json",
            {},
            json.dumps(data).encode(),
            transport.ORIGIN + path,
        )

    monkeypatch.setattr(transport, "_request", provider)
    monkeypatch.setattr(control_worker, "_RECONCILE_DELAY", timedelta(0))
    monkeypatch.setattr(automatic_worker, "_RECONCILE_DELAY", timedelta(0))
    monkeypatch.setattr(jobs, "retry_delay", lambda _: timedelta(0))
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        inbound_settings=InboundSettings(tick_secret=SecretStr(_TICK_SECRET), tick_max_jobs=10),
        image_storage=storage,
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        platform = await _register(
            client,
            {
                "name": "Обновления",
                "credentials": {"token": token},
                "destinations": [
                    {"language": "ru", "url": _URL},
                    {"language": "en", "enabled": False},
                    {"language": "sr-Latn", "enabled": False},
                ],
            },
        )
        assert platform["adapter"] == "whatsapp" and token not in json.dumps(platform)
        [channel] = [item for item in platform["destinations"] if item["enabled"]]
        route = f"/api/v1/channels/control-routes/{channel['control_route_id']}"
        before = (await client.get(route)).json()
        assert before["qualified_at"] is None and not posts
        approved = await client.post(
            route + "/approvals",
            headers=csrf(client),
            json={
                "expected_route_token": before["route_token"],
                "text": _CONTROL,
                "scheduled_at": (utc_now() - timedelta(seconds=1)).isoformat(),
            },
        )
        assert approved.status_code == 200, approved.text
        for _ in range(2):
            await _tick(client)
        assert (await client.get(route)).json()["qualified_at"]
        assert [p["text"]["body"] for p in posts] == [_CONTROL]

        created = await client.post(
            "/api/v1/content",
            headers=csrf(client),
            json={
                "language": "ru",
                "title": _TITLE,
                "text": _TEXT,
                "author_approved": True,
            },
        )
        assert created.status_code == 201, created.text
        draft_id = created.json()["id"]
        base = f"/api/v1/content/{draft_id}"
        version = created.json()["version"]
        if scenario == "photo":
            uploaded = await _upload(client, base, csrf(client), _png("blue"), version)
            assert uploaded.status_code == 200, uploaded.text
            version = uploaded.json()["version"]
        languages = await client.put(
            base + "/release-languages",
            headers=csrf(client),
            json={
                "version": version,
                "languages": ["ru"],
            },
        )
        assert languages.status_code == 200, languages.text
        review = (await client.get(base + "/review")).json()
        accepted = await client.post(
            base + "/review",
            headers=csrf(client),
            json={
                "expected_version": review["version"],
                "expected_review_token": review["review_token"],
                "decision": "accepted",
            },
        )
        assert accepted.status_code == 200, accepted.text
        preview = await _choose(client, draft_id, 0, [platform["name"]])
        [variant] = preview["destination_texts"]
        assert variant["state"] == "fits" and variant["rendered"] == f"*{_TITLE}*\n\n{_TEXT}"
        assert len(posts) == 1
        released = await client.post(
            f"/api/v1/approvals/{draft_id}",
            headers=csrf(client),
            json={
                "expected_preview_token": preview["preview_token"],
                "publish_now": True,
            },
        )
        assert released.status_code == 200, released.text
        for _ in range(10 if scenario == "repeated-failure" else 4):
            await _tick(client)
        history_path = f"/api/v1/distribution/{draft_id}/automatic"
        [delivery] = (await client.get(history_path)).json()
        assert delivery["destination_id"] == channel["id"]
        assert len(submissions) == delivery["send_number"] + 1
        if scenario == "repeated-failure":
            assert 1 < delivery["send_number"] <= 8 and delivery["job_state"] == "dead_letter"
            assert delivery["attempt_state"] == "absent"
            await _tick(client)
            assert (await client.get(history_path)).json() == [delivery]
            assert len(submissions) == delivery["send_number"] + 1 and not wire.dials
            return
        assert delivery["send_number"] == (2 if scenario == "confirmed-failure" else 1)
        if scenario == "provider-size-limit":
            assert delivery["attempt_state"] == "absent" and delivery["rejection"] == "invalid_post"
            assert len(posts) == 1 and not wire.dials
            return
        expected_status = (
            "unknown"
            if scenario
            in {
                "lost-response",
                "http-202",
                "missing-status",
                "unrelated-failure",
                "incomplete-failure",
            }
            else "published"
        )
        assert delivery["attempt_state"] == expected_status
        assert len(posts) == len(submissions)
        if scenario == "confirmed-failure":
            assert posts[2]["text"] == posts[1]["text"] and posts[2]["id"] != posts[1]["id"]
        rendered = posts[1]["image"]["caption"] if scenario == "photo" else posts[1]["text"]["body"]
        assert rendered == variant["rendered"]
        assert not wire.dials
