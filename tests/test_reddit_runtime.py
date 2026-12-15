import json
from datetime import timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_editorial_images import ImageStorageFixture, _png, _upload
from test_publication_targets import _choose, _register
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login
from test_telegram_publication_runtime import vault_settings as vault_settings

from aelev_media_engine import jobs
from aelev_media_engine.adapters.reddit import transport
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import automatic_worker, control_worker
from aelev_media_engine.security.egress import (
    CredentialReference,
    ExternalRequestError,
    ExternalResponse,
)

_COMMUNITY = "fixture"
_ORIGIN = "https://media-engine-test-123ab-external.devvit.net"
_IDENTITY = {"community": _COMMUNITY, "community_id": "t5_123ab"}
_TOKEN = "devvit_at_fixture_12"
_CONTROL = "Проверка маршрута"
_ARTICLE = "Обычный выпуск"
_BODY = "Тестовый текст со ссылкой https://example.org/research."


@pytest.mark.postgres
@pytest.mark.usefixtures("daily_backup_done")
async def test_reddit_recovers_control_ack_and_blocks_unsupported_photo(
    migrated_schema: Settings,
    vault_settings: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posts: dict[str, tuple[dict[str, Any], str, str]] = {}
    sends = []

    async def respond(
        scope: object, url: str, credential: CredentialReference, **options: Any
    ) -> ExternalResponse:
        assert scope == credential.scope
        assert credential.origin == _ORIGIN
        assert options["max_redirects"] == 0 and options["allowed_origins"] == (_ORIGIN,)
        assert url.startswith(_ORIGIN + "/external/media-engine/v1/")
        payload = json.loads(options["publication_json"])
        assert payload["community"] == _COMMUNITY and payload["flair"] == "News"
        operation = url.rsplit("/", 1)[1]
        if operation == "ready":
            reply = {**_IDENTITY, "state": "ready", "subscribers": 15}
        else:
            assert payload["community_id"] == _IDENTITY["community_id"]
            attempt = payload["attempt_id"]
            assert str(options["idempotency_key"]) == attempt
            if operation == "publish":
                assert attempt not in posts
                sends.append(attempt)
                identifier = f"t3_{100 + len(posts)}"
                posts[attempt] = (payload, identifier, utc_now().isoformat())
                if payload["title"] == _CONTROL:
                    raise ExternalRequestError("timeout")
                reply = {**_IDENTITY, "state": "accepted", "post_id": identifier}
            else:
                assert operation == "lookup"
                previous, identifier, published_at = posts[attempt]
                assert (payload["title"], payload["body"]) == (
                    previous["title"],
                    previous["body"],
                )
                reply = {
                    **_IDENTITY,
                    "state": "published",
                    "post_id": identifier,
                    "published_at": published_at,
                }
        return ExternalResponse(200, "application/json", {}, json.dumps(reply).encode(), url)

    monkeypatch.setattr(transport, "request_external", respond)
    monkeypatch.setattr(control_worker, "_RECONCILE_DELAY", timedelta(0))
    monkeypatch.setattr(automatic_worker, "_RECONCILE_DELAY", timedelta(0))
    monkeypatch.setattr(jobs, "retry_delay", lambda _attempt: timedelta(0))
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        image_storage=ImageStorageFixture(),
        inbound_settings=InboundSettings(tick_secret=SecretStr(_TICK_SECRET)),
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
                "name": "Проверка Reddit",
                "credentials": {"installation_url": _ORIGIN, "token": _TOKEN, "flair": "News"},
                "destinations": [
                    {"language": "ru", "url": "https://www.reddit.com/r/Fixture/"},
                    {"language": "en", "enabled": False},
                    {"language": "sr-Latn", "enabled": False},
                ],
            },
        )
        assert platform["adapter"] == "reddit"
        assert _TOKEN not in json.dumps(platform)
        destination = next(item for item in platform["destinations"] if item["language"] == "ru")
        route_path = f"/api/v1/channels/control-routes/{destination['control_route_id']}"
        route = (await client.get(route_path)).json()
        control = await client.post(
            route_path + "/approvals",
            headers=csrf(client),
            json={
                "expected_route_token": route["route_token"],
                "scheduled_at": (utc_now() - timedelta(seconds=1)).isoformat(),
                "title": _CONTROL,
                "text": "Контрольный текст.",
            },
        )
        assert control.status_code == 200, control.text
        for _ in range(3):
            await _tick(client)
        route = (await client.get(route_path)).json()
        assert route["qualified_at"], (route, sends)

        material = await client.post(
            "/api/v1/content",
            headers=csrf(client),
            json={"language": "ru", "title": _ARTICLE, "text": _BODY, "author_approved": True},
        )
        assert material.status_code == 201, material.text
        draft = material.json()
        base = f"/api/v1/content/{draft['id']}"
        languages = await client.put(
            base + "/release-languages",
            headers=csrf(client),
            json={"version": draft["version"], "languages": ["ru"]},
        )
        assert languages.status_code == 200, languages.text
        uploaded = await _upload(
            client, base, csrf(client), _png("blue"), languages.json()["version"]
        )
        assert uploaded.is_success, uploaded.text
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
        preview = await _choose(client, draft["id"], 0, [platform["name"]])
        release = await client.post(
            f"/api/v1/approvals/{draft['id']}",
            headers=csrf(client),
            json={"expected_preview_token": preview["preview_token"], "publish_now": True},
        )
        assert release.status_code == 409, release.text
        assert preview["destination_texts"][0]["state"] == "invalid"
        for _ in range(2):
            await _tick(client)
        assert len(sends) == 1
