import json
from collections.abc import Mapping
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import JsonValue, SecretStr
from sqlalchemy import select
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_editorial_images import ImageStorageFixture, _png, _upload
from test_publication_targets import Sessions, _register
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login
from test_telegram_publication_runtime import vault_settings as vault_settings

from aelev_media_engine import jobs
from aelev_media_engine.adapters.linkedin import account, metrics, publisher
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import automatic_worker, control_worker
from aelev_media_engine.publication.automatic_models import AutomaticDeliveryAttempt
from aelev_media_engine.security.egress import ExternalResponse

_TOKEN = "preview-linkedin-member-token"
_SECOND_TOKEN = "preview-linkedin-other-member"
_COMPANY = "123456"
_SECOND_COMPANY = "123457"
_AUTHOR = f"urn:li:organization:{_COMPANY}"
_IMAGE_ID = "urn:li:image:C4D10AQFfixture"
_UPLOAD = "https://www.linkedin.com/dms-uploads/C4D10AQFfixture/uploaded-image/0?sig=fixture"


@pytest.mark.postgres
@pytest.mark.parametrize("limited_media_status", [False, True])
async def test_linkedin_organization_connects_and_publishes(
    migrated_schema: Settings,
    database_sessions: Sessions,
    daily_backup_done: None,
    vault_settings: None,
    monkeypatch: pytest.MonkeyPatch,
    limited_media_status: bool,
) -> None:
    posts: dict[str, dict[str, Any]] = {}
    calls: list[tuple[str, str]] = []
    photo = _png("blue", size=(320, 320))
    sent_photo = False
    status_checks = 0

    async def rest(
        method: str, path: str, token: SecretStr, *, data: Mapping[str, JsonValue] | None = None
    ) -> ExternalResponse:
        nonlocal status_checks
        calls.append((method, path))
        route = urlsplit(path)
        params = parse_qs(route.query)
        headers: dict[str, str] = {}
        result: dict[str, Any]
        status = 200
        if token.get_secret_value() == _SECOND_TOKEN:
            assert method == "GET"
            assert route.path in {
                "/rest/organizations",
                "/rest/organizationAuthorizations",
                "/rest/posts",
            }
            company, slug = _SECOND_COMPANY, "editorial-news-english"
        else:
            assert token.get_secret_value() == _TOKEN
            company, slug = _COMPANY, "editorial-news"
        author = f"urn:li:organization:{company}"
        if method == "GET" and route.path == "/rest/organizations":
            assert params == {"q": ["vanityName"], "vanityName": [slug]}
            result = {"elements": [{"id": int(company), "vanityName": slug}]}
        elif method == "GET" and route.path == "/rest/organizationAuthorizations":
            result = {
                "elements": [
                    {
                        "elements": [
                            {
                                "organization": author,
                                "action": {
                                    "OrganizationContentAuthorizationAction": {
                                        "actionType": "ORGANIC_SHARE_CREATE"
                                    }
                                },
                                "status": {"com.linkedin.organization.Approved": {}},
                            }
                        ]
                    }
                ]
            }
        elif method == "GET" and route.path == "/rest/posts":
            assert params["author"] == [author]
            result = {"elements": []}
        elif method == "GET" and route.path.startswith("/rest/posts/"):
            result = posts[unquote(route.path.removeprefix("/rest/posts/"))]
        elif method == "POST" and route.path == "/rest/images":
            assert params == {"action": ["initializeUpload"]}
            assert data == {"initializeUploadRequest": {"owner": _AUTHOR}}
            result = {
                "value": {
                    "image": _IMAGE_ID,
                    "uploadUrl": _UPLOAD,
                    "uploadUrlExpiresAt": int(
                        (utc_now() + timedelta(minutes=1)).timestamp() * 1000
                    ),
                }
            }
        elif method == "GET" and route.path.startswith("/rest/images/"):
            assert sent_photo and unquote(route.path.removeprefix("/rest/images/")) == _IMAGE_ID
            status_checks += 1
            if limited_media_status and status_checks == 1:
                status, headers, result = 429, {"retry-after": "1"}, {}
            else:
                result = {"id": _IMAGE_ID, "owner": _AUTHOR, "status": "AVAILABLE"}
        elif method == "GET" and route.path == "/rest/organizationalEntityShareStatistics":
            result = {"elements": []}
        else:
            assert method == "POST" and route.path == "/rest/posts" and data is not None
            assert data["author"] == _AUTHOR
            if not posts:
                assert data["commentary"] == "Проверка страницы"
                assert "content" not in data
            else:
                assert sent_photo and data["content"] == {"media": {"id": _IMAGE_ID}}
                assert data["commentary"] == "Выпуск\n\nСборка готова. https://example.org/result"
            post_id = f"urn:li:share:{7010000000000000000 + len(posts)}"
            posts[post_id] = {
                **data,
                "id": post_id,
                "publishedAt": int(utc_now().timestamp() * 1000),
            }
            headers = {"x-restli-id": post_id}
            status, result = 201, {}
        return ExternalResponse(
            status,
            "application/json",
            headers,
            json.dumps(result).encode(),
            "https://api.linkedin.com" + path,
        )

    async def upload(
        url: str, token: SecretStr, content: bytes, media_type: str
    ) -> ExternalResponse:
        nonlocal sent_photo
        assert url == _UPLOAD and token.get_secret_value() == _TOKEN
        assert content == photo and media_type == "image/png"
        assert not sent_photo
        sent_photo = True
        return ExternalResponse(201, None, {}, b"", _UPLOAD)

    monkeypatch.setattr(account, "linkedin_request", rest)
    monkeypatch.setattr(metrics, "linkedin_request", rest)
    monkeypatch.setattr(publisher, "linkedin_request", rest)
    monkeypatch.setattr(publisher, "linkedin_upload", upload)
    monkeypatch.setattr(control_worker, "_RECONCILE_DELAY", timedelta(0))
    monkeypatch.setattr(automatic_worker, "_RECONCILE_DELAY", timedelta(0))
    monkeypatch.setattr(jobs, "retry_delay", lambda _attempt: timedelta(0))
    if limited_media_status:
        monkeypatch.setattr(publisher, "_retry_at", lambda _: utc_now() - timedelta(seconds=1))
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
        russian: dict[str, Any] = {
            "language": "ru",
            "url": "https://linkedin.com/company/editorial-news/",
        }
        english: dict[str, Any] = {"language": "en", "enabled": False}
        platform_body: dict[str, Any] = {
            "name": "Страница организации",
            "destinations": [russian, english, {"language": "sr-Latn", "enabled": False}],
        }
        if limited_media_status:
            platform_body["credential_mode"] = "separate"
            russian["credentials"] = {"token": _TOKEN}
            english.update(
                enabled=True,
                url="https://linkedin.com/company/editorial-news-english/",
                credentials={"token": _SECOND_TOKEN},
            )
        else:
            platform_body["credentials"] = {"token": _TOKEN}
        platform = await _register(client, platform_body)
        assert platform["adapter"] == "linkedin" and _TOKEN not in str(platform)
        assert _SECOND_TOKEN not in str(platform)
        assert {
            item["language"] for item in platform["destinations"] if item["credentials_configured"]
        } == ({"ru", "en"} if limited_media_status else {"ru"})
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
        assert (await client.get(route_path)).json()["qualified_at"], calls
        assert len(posts) == 1

        draft_reply = await client.post(
            "/api/v1/content",
            headers=headers,
            json={
                "language": "ru",
                "title": "Выпуск",
                "text": "Сборка готова. https://example.org/result",
                "author_approved": True,
            },
        )
        assert draft_reply.status_code == 201, draft_reply.text
        draft = draft_reply.json()
        base = f"/api/v1/content/{draft['id']}"
        attachment = await _upload(client, base, headers, photo, draft["version"])
        assert attachment.status_code == 200, attachment.text
        languages = await client.put(
            base + "/release-languages",
            headers=headers,
            json={"version": attachment.json()["version"], "languages": ["ru"]},
        )
        assert languages.status_code == 200, languages.text
        original = (await client.get(base + "/review")).json()
        reviewed = await client.post(
            base + "/review",
            headers=headers,
            json={
                "expected_version": original["version"],
                "expected_review_token": original["review_token"],
                "decision": "accepted",
            },
        )
        assert reviewed.status_code == 200, reviewed.text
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
        for _ in range(6):
            await _tick(client)
        listing = await client.get(f"/api/v1/distribution/{draft['id']}/automatic")
        assert listing.status_code == 200, listing.text
        [delivery] = listing.json()
        assert delivery["attempt_state"] == "published", (delivery, calls)
        assert delivery["send_number"] == (2 if limited_media_status else 1)
        assert status_checks == (2 if limited_media_status else 1)
        assert calls.count(("POST", "/rest/images?action=initializeUpload")) == 1
        assert sent_photo and len(posts) == 2
        async with database_sessions() as session:
            stage = await session.scalar(
                select(AutomaticDeliveryAttempt.prepared_media_reference).where(
                    AutomaticDeliveryAttempt.draft_id == UUID(draft["id"])
                )
            )
        assert stage == _IMAGE_ID
