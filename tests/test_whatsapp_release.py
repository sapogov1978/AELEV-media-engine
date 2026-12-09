import json
from base64 import b64decode
from datetime import timedelta
from typing import Any
from uuid import uuid4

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
_URL = f"https://whatsapp.com/channel/{_CODE}"
_CONTROL = "Проверка канала"
_TITLE = "Новости редакции"
_TEXT = "Разбираем результаты исследования."


@pytest.mark.parametrize("scenario", ["text", "photo", "lost-response", "unknown", "rejected"])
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
    monkeypatch.setenv("AELEV_MEDIA_WHATSAPP_WEB_URL", "http://whatsapp-web:8787")
    monkeypatch.setenv("AELEV_MEDIA_WHATSAPP_WEB_SECRET", "S" * 48)
    device_sessions: set[str] = set()

    async def provider(
        credential: SecretStr, path: str, payload: dict[str, object] | None = None
    ) -> ExternalResponse:
        device_sessions.add(credential.get_secret_value())
        status = 200
        data: dict[str, Any]
        if path == "/v1/session/claim":
            assert payload == {}
            data = {"status": "claimed"}
        elif path == "/v1/session":
            data = {"status": "connected"}
        elif path.startswith("/v1/channels"):
            data = {
                "channels": [{"id": _CODE, "url": _URL, "name": "Новости", "can_publish": True}]
            }
        elif path == "/v1/messages":
            assert (
                payload is not None
                and payload["channel_id"] == _CODE
                and payload["channel_url"] == _URL
            )
            submissions.append(str(payload["request_id"]))
            if scenario == "rejected" and len(submissions) > 1:
                data = {"status": "absent", "reason": "invalid_post"}
                status = 413
            else:
                message = {
                    "id": payload["request_id"],
                    "channel_id": _CODE,
                    "status": "published",
                    "message_id": f"ui-post-{len(posts) + 1}",
                }
                posts.append({**message, "text": payload["text"], "image": payload.get("image")})
                data = message
                if len(posts) == 2 and scenario == "lost-response":
                    raise ExternalRequestError("timeout")
                if len(posts) == 2 and scenario == "unknown":
                    status = 202
                    data = {"id": payload["request_id"], "channel_id": _CODE, "status": "unknown"}
        else:
            msg_id = path.split("?", 1)[0].rsplit("/", 1)[1]
            [message] = [p for p in posts if p["id"] == msg_id]
            data = dict(message)
            if len(posts) == 2 and scenario == "unknown":
                data["status"] = "unknown"
        return ExternalResponse(
            status, "application/json", {}, json.dumps(data).encode(), "http://whatsapp-web" + path
        )

    monkeypatch.setattr(transport, "request", provider)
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
                "adapter": "whatsapp",
                "destinations": [
                    {"language": "ru", "enabled": False},
                    {"language": "en", "enabled": False},
                    {"language": "sr-Latn", "enabled": False},
                ],
            },
        )
        assert platform["adapter"] == "whatsapp"
        setup = "/api/v1/channels/whatsapp/pair"
        base_setup = {
            "platform_id": platform["id"],
            "expected_version": platform["version"],
            "language": None,
        }

        async def pair(action, body):
            return await client.post(f"{setup}/{action}", headers=csrf(client), json=body)

        start = await pair("start", base_setup)
        assert start.status_code == 200, start.text
        body = {**base_setup, "attempt": start.json()["attempt"]}
        assert (await pair("start", base_setup)).json()["attempt"] == body["attempt"]
        invalid = await pair("status", {**body, "attempt": str(uuid4())})
        assert invalid.status_code == 409
        status = await pair("status", body)
        assert status.status_code == 200, status.text
        assert status.json()["channels"] == [{"url": _URL, "name": "Новости"}]
        assert "no-store" in status.headers["cache-control"]
        finish = {**body, "destinations": [{"language": "ru", "url": _URL}]}
        result = await pair("finish", finish)
        assert result.status_code == 200, result.text
        assert (await pair("finish", finish)).status_code == 409
        platform = next(
            p
            for p in (await client.get("/api/v1/channels")).json()
            if p["id"] == base_setup["platform_id"]
        )
        assert len(device_sessions) == 1 and next(iter(device_sessions)) not in json.dumps(platform)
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
        assert [p["text"] for p in posts] == [_CONTROL]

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
        for _ in range(4):
            await _tick(client)
        history_path = f"/api/v1/distribution/{draft_id}/automatic"
        [delivery] = (await client.get(history_path)).json()
        assert delivery["destination_id"] == channel["id"]
        assert len(submissions) == delivery["send_number"] + 1
        assert delivery["send_number"] == 1
        if scenario == "rejected":
            assert delivery["attempt_state"] == "absent" and delivery["rejection"] == "invalid_post"
            assert len(posts) == 1
            return
        assert delivery["attempt_state"] == ("unknown" if scenario == "unknown" else "published")
        assert len(posts) == 2 and len(set(submissions)) == 2
        assert posts[1]["text"] == variant["rendered"]
        if scenario == "photo":
            image = posts[1]["image"]
            assert image["mime_type"] == "image/png"
            assert [b64decode(image["data"], validate=True)] == list(storage.objects.values())
        else:
            assert posts[1]["image"] is None
        assert not wire.dials


async def test_pairing_is_private_and_separate_for_each_selected_language(
    migrated_schema: Settings, vault_settings: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from base64 import b64encode

    from test_whatsapp_account import channel, reply

    monkeypatch.setenv("AELEV_MEDIA_WHATSAPP_WEB_URL", "http://whatsapp-web:8787")
    monkeypatch.setenv("AELEV_MEDIA_WHATSAPP_WEB_SECRET", "S" * 48)
    scanned = False
    claim_error = False
    confirmed_profiles = []
    code_by_profile: dict[str, str] = {}
    qr = "data:image/png;base64," + b64encode(_png("blue")).decode()

    async def device(profile: SecretStr, path: str, payload=None):
        key = profile.get_secret_value()
        if path == "/v1/session/claim":
            assert scanned and payload == {}
            if claim_error:
                return reply({"status": "unknown"}, 503)
            confirmed_profiles.append(key)
            return reply({"status": "claimed"})
        if path == "/v1/session":
            if not scanned:
                return reply({"status": "qr", "qr": qr})
            return reply({"status": "connected"})
        assert path.startswith("/v1/channels")
        code = code_by_profile.setdefault(key, ["A" * 24, "B" * 24][min(len(code_by_profile), 1)])
        return reply({"channels": [channel(code)]})

    monkeypatch.setattr(transport, "request", device)
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)})
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as other,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        await login(other, "owner", _OWNER_PASSWORD)
        options = {
            "name": "Каналы",
            "adapter": "whatsapp",
            "credential_mode": "separate",
            "destinations": [
                {"language": lang, "enabled": False} for lang in ["ru", "en", "sr-Latn"]
            ],
        }
        platform = await _register(client, options)
        root = "/api/v1/channels/whatsapp/pair/"
        for index, language in enumerate(["ru", "en"]):
            body = {
                "language": language,
                "platform_id": platform["id"],
                "expected_version": platform["version"],
            }
            unauthorized = await client.post(root + "start", json=body)
            assert unauthorized.status_code == 403
            start = await client.post(root + "start", json=body, headers=csrf(client))
            assert start.status_code == 200, start.text
            attempt = {**body, "attempt": start.json()["attempt"]}
            stolen = await other.post(root + "status", json=attempt, headers=csrf(other))
            assert stolen.status_code == 409
            scanned = False
            status = await client.post(root + "status", json=attempt, headers=csrf(client))
            assert status.json() == {"status": "qr", "qr": qr, "attempt": attempt["attempt"]}
            url = "https://whatsapp.com/channel/" + ["A" * 24, "B" * 24][index]
            finish = {**attempt, "destinations": [{"language": language, "url": url}]}
            paired = await client.post(root + "finish", json=finish, headers=csrf(client))
            assert paired.status_code == 409
            scanned = True
            status = await client.post(root + "status", json=attempt, headers=csrf(client))
            assert status.json()["channels"][0]["url"] == url
            wrong = {
                **finish,
                "destinations": [
                    {"language": language, "url": "https://whatsapp.com/channel/" + "W" * 24}
                ],
            }
            assert (
                await client.post(root + "finish", json=wrong, headers=csrf(client))
            ).status_code == 422
            assert len(confirmed_profiles) == index
            claim_error = True
            rejected = await client.post(root + "finish", json=finish, headers=csrf(client))
            assert rejected.status_code == 503
            unchanged = (await client.get("/api/v1/channels")).json()[0]
            assert unchanged == platform
            assert (
                await client.post(root + "status", json=attempt, headers=csrf(client))
            ).status_code == 200
            claim_error = False
            assert (
                await client.post(root + "finish", json=finish, headers=csrf(client))
            ).status_code == 200
            assert len(confirmed_profiles) == index + 1
            platform = (await client.get("/api/v1/channels")).json()[0]
        assert set(confirmed_profiles) == set(code_by_profile)
        assert len(code_by_profile) == 2
        assert [d["credentials_configured"] for d in platform["destinations"] if d["enabled"]] == [
            True,
            True,
        ]
        assert not platform["shared_credentials_configured"]
        attack = {
            **options,
            "credential_mode": "shared",
            "credentials": {"session_id": next(iter(code_by_profile))},
        }
        # Наличие настоящего UUID профиля не даёт права внести его через обычную форму.
        assert (
            await client.post("/api/v1/channels", json=attack, headers=csrf(client))
        ).status_code == 422
