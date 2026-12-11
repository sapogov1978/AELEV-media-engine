from datetime import timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_editorial_images import ImageStorageFixture, _png, _upload
from test_publication_targets import _register
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login
from test_telegram_publication_runtime import vault_settings as vault_settings

from aelev_media_engine import jobs
from aelev_media_engine.adapters.facebook import account, metrics, publisher
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import automatic_worker, control_worker

_TOKEN = "fixture-page-access-token"
_ENGLISH_TOKEN = "fixture-english-page-token"
_PAGE = "1042"
_ENGLISH_PAGE = "1043"


@pytest.mark.postgres
@pytest.mark.parametrize("separate_access", [False, True])
async def test_facebook_page_connects_and_releases_a_photo(
    migrated_schema: Settings,
    daily_backup_done: None,
    vault_settings: None,
    monkeypatch: pytest.MonkeyPatch,
    separate_access: bool,
) -> None:
    posts: dict[str, dict[str, Any]] = {}
    calls: list[tuple[str, str]] = []
    photo_bytes = _png("blue", size=(320, 320))
    expected_body = "Результат\n\nСборка работает. https://example.org/result"

    async def graph(
        method: str,
        path: str,
        token: SecretStr,
        *,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        photo: tuple[bytes, str] | None = None,
    ) -> dict[str, Any]:
        if (method, path) == ("GET", "/me") and token.get_secret_value() == _ENGLISH_TOKEN:
            return {"id": _ENGLISH_PAGE, "category": "Media"}
        assert token.get_secret_value() == _TOKEN
        calls.append((method, path))
        if method == "GET":
            if path == "/me":
                return {
                    "id": _PAGE,
                    "category": "Media",
                    "link": f"https://www.facebook.com/{_PAGE}",
                }
            return posts[path.removeprefix("/")]
        assert method == "POST" and data is not None
        post_id = f"{_PAGE}_{2021 + len(posts)}"
        post = {
            "id": post_id,
            "from": {"id": _PAGE},
            "is_published": True,
            "created_time": utc_now().isoformat(),
            "permalink_url": f"https://www.facebook.com/{_PAGE}/posts/{post_id.split('_')[1]}",
        }
        if path == f"/{_PAGE}/feed":
            assert photo is None and data["message"] == "Проверка страницы"
            posts[post_id] = {**post, "message": data["message"]}
            return {"id": post_id}
        assert path == f"/{_PAGE}/photos"
        assert photo == (photo_bytes, "image/png")
        assert data["caption"] == expected_body
        posts[post_id] = {
            **post,
            "message": data["caption"],
            "attachments": {"data": [{"media_type": "photo", "target": {"id": "3022"}}]},
        }
        return {"id": "3022", "post_id": post_id}

    monkeypatch.setattr(account, "facebook_graph", graph)
    monkeypatch.setattr(metrics, "facebook_graph", graph)
    monkeypatch.setattr(publisher, "facebook_graph", graph)
    monkeypatch.setattr(control_worker, "_RECONCILE_DELAY", timedelta(0))
    monkeypatch.setattr(automatic_worker, "_RECONCILE_DELAY", timedelta(0))
    monkeypatch.setattr(jobs, "retry_delay", lambda _attempt: timedelta(0))
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        image_storage=ImageStorageFixture(),
        inbound_settings=InboundSettings(tick_secret=SecretStr(_TICK_SECRET), tick_max_jobs=1),
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://newsroom.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        headers = csrf(client)
        russian: dict[str, Any] = {"language": "ru", "url": f"https://www.facebook.com/{_PAGE}"}
        english: dict[str, Any] = {"language": "en", "enabled": False}
        request: dict[str, Any] = {
            "name": "Страница редакции",
            "destinations": [russian, english, {"language": "sr-Latn", "enabled": False}],
        }
        if separate_access:
            request["credential_mode"] = "separate"
            russian["credentials"] = {"token": _TOKEN}
            english.update(
                enabled=True,
                url=f"https://www.facebook.com/{_ENGLISH_PAGE}",
                credentials={"token": _ENGLISH_TOKEN},
            )
        else:
            request["credentials"] = {"token": _TOKEN}
        platform = await _register(client, request)
        assert platform["adapter"] == "facebook"
        assert _TOKEN not in str(platform) and _ENGLISH_TOKEN not in str(platform)
        assert {
            item["language"] for item in platform["destinations"] if item["credentials_configured"]
        } == ({"ru", "en"} if separate_access else {"ru"})
        destination = next(item for item in platform["destinations"] if item["language"] == "ru")
        assert destination["credentials_configured"]
        route_path = f"/api/v1/channels/control-routes/{destination['control_route_id']}"
        route = (await client.get(route_path)).json()
        control = await client.post(
            route_path + "/approvals",
            headers=headers,
            json={"expected_route_token": route["route_token"], "text": "Проверка страницы"},
        )
        assert control.status_code == 200, control.text
        for _ in range(3):
            await _tick(client)
        route = (await client.get(route_path)).json()
        assert route["qualified_at"], (route, calls)
        assert list(posts) == [f"{_PAGE}_2021"]

        draft_reply = await client.post(
            "/api/v1/content",
            headers=headers,
            json={
                "language": "ru",
                "title": "Результат",
                "text": "Сборка работает. https://example.org/result",
                "author_approved": True,
            },
        )
        assert draft_reply.status_code == 201, draft_reply.text
        draft = draft_reply.json()
        base = f"/api/v1/content/{draft['id']}"
        attachment = await _upload(client, base, headers, photo_bytes, draft["version"])
        assert attachment.status_code == 200, attachment.text
        languages = await client.put(
            base + "/release-languages",
            headers=headers,
            json={"version": attachment.json()["version"], "languages": ["ru"]},
        )
        assert languages.status_code == 200, languages.text
        original = (await client.get(base + "/review")).json()
        accepted = await client.post(
            base + "/review",
            headers=headers,
            json={
                "expected_version": original["version"],
                "expected_review_token": original["review_token"],
                "decision": "accepted",
            },
        )
        assert accepted.status_code == 200, accepted.text
        endpoint = f"/api/v1/approvals/{draft['id']}"
        preview = await client.put(
            endpoint + "/destinations",
            headers=headers,
            json={
                "expected_version": 0,
                "platform_names": [platform["name"]],
                "automatic_routes": {destination["id"]: destination["control_route_id"]},
            },
        )
        assert preview.status_code == 200, preview.text
        accepted = await client.post(
            endpoint,
            headers=headers,
            json={"expected_preview_token": preview.json()["preview_token"], "publish_now": True},
        )
        assert accepted.status_code == 200, accepted.text
        for _ in range(4):
            await _tick(client)
        listing = await client.get(f"/api/v1/distribution/{draft['id']}/automatic")
        assert listing.status_code == 200, listing.text
        [delivery] = listing.json()
        assert delivery["attempt_state"] == "published", delivery
        assert delivery["send_number"] == 1
        assert list(posts) == [f"{_PAGE}_2021", f"{_PAGE}_2022"]
