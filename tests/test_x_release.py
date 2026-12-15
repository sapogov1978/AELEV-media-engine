import asyncio
import json
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from conftest import run_cli
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_editorial_bot_commands import EditorChat
from test_editorial_bot_ingress import _BOT, _SECRET, _actor, _bot_buttons
from test_editorial_images import ImageStorageFixture, _jpeg, _upload
from test_external_egress import Wire
from test_external_egress import wire as wire
from test_publication_targets import Sessions, _choose, _register
from test_security_api import (
    _AUTHOR_PASSWORD,
    _BOOTSTRAP_TOKEN,
    _OWNER_PASSWORD,
    _TELEGRAM_USER,
    create_owner,
    csrf,
    login,
)
from test_telegram_publication_runtime import vault_settings as vault_settings

from aelev_media_engine import jobs
from aelev_media_engine.adapters.x import account
from aelev_media_engine.adapters.x.metrics import XMetrics
from aelev_media_engine.adapters.x.publisher import XPublisher
from aelev_media_engine.ai.responses import OpenAIResponses, ResponsesResult
from aelev_media_engine.ai.settings import OpenAISettings
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.image_api import DraftImageView
from aelev_media_engine.editorial.model_admission import ModelAdmission
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import automatic_worker, control_worker
from aelev_media_engine.publication.schemas import DestinationText
from aelev_media_engine.publication.variant_jobs import ShortText
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse

pytestmark = pytest.mark.postgres

_USERNAME = "example_editor"
_DESTINATION = f"https://x.com/{_USERNAME}"
_CONTROL = "Проверка маршрута"
_BODY = "Сборка стала воспроизводимой."


def _response(status: int, data: dict[str, Any]) -> ExternalResponse:
    return ExternalResponse(
        status,
        "application/json",
        {},
        json.dumps({"data": data}).encode(),
        "https://api.x.com/2/tweets",
    )


@pytest.mark.parametrize(
    "scenario",
    ["confirmed", "lost-create-response", "edited-in-bot", "model-proposal", "rate-limited"],
)
async def test_x_qualified_account_publishes_exact_approval_once(
    migrated_schema: Settings,
    database_sessions: Sessions,
    vault_settings: None,
    wire: Wire,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    credentials = {
        "access_token": "fixture-user-access-token",
        "refresh_token": "fixture-refresh-token",
        "client_id": "fixture-client-id",
    }
    posts: dict[str, tuple[str, datetime]] = {}
    attempted: set[UUID] = set()
    expected_body = _BODY

    async def identity(token: SecretStr) -> tuple[str, str]:
        assert token.get_secret_value() == credentials["access_token"]
        return "1001", _USERNAME

    async def create(
        _self: XPublisher, text: str, media_id: str | None, *, attempt_id: UUID
    ) -> ExternalResponse:
        assert media_id == (None if text == _CONTROL else "8877")
        assert attempt_id not in attempted
        attempted.add(attempt_id)
        if scenario == "rate-limited" and text != _CONTROL:
            return ExternalResponse(
                429,
                "application/json",
                {"retry-after": "7200"},
                b"{}",
                "https://api.x.com/2/tweets",
            )
        post_id = str(2000 + len(posts))
        posts[post_id] = (text, utc_now())
        if scenario == "lost-create-response" and text != _CONTROL:
            raise ExternalRequestError("timeout")
        return _response(201, {"id": post_id, "text": text})

    async def read(_self: XPublisher, post_id: str) -> ExternalResponse:
        text, timestamp = posts[post_id]
        return _response(
            200,
            {
                "id": post_id,
                "text": text,
                "author_id": "1001",
                "created_at": timestamp.isoformat(),
                "attachments": {"media_keys": [] if text == _CONTROL else ["3_8877"]},
            },
        )

    async def metrics(_self: XMetrics, _account: account.XAccount, path: str) -> dict[str, object]:
        if path.startswith("/2/users/"):
            return {"id": "1001", "public_metrics": {"followers_count": 12}}
        return {"id": path.split("/")[3].split("?")[0], "author_id": "1001", "public_metrics": {}}

    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_USERNAME", _BOT)
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_WEBHOOK_SECRET", _SECRET)
    monkeypatch.delenv("AELEV_MEDIA_EDITORIAL_BOT_TOKEN", raising=False)
    monkeypatch.setattr(XMetrics, "_read", metrics)
    monkeypatch.setattr(account, "authenticated_user", identity)
    monkeypatch.setattr(XPublisher, "_create_post", create)
    monkeypatch.setattr(XPublisher, "_get_post", read)
    monkeypatch.setattr(control_worker, "_RECONCILE_DELAY", timedelta(0))
    monkeypatch.setattr(automatic_worker, "_RECONCILE_DELAY", timedelta(0))
    monkeypatch.setattr(jobs, "retry_delay", lambda _attempt: timedelta(0))
    model_calls = []

    class Shortener:
        async def shorten(self, item: DestinationText, admit: ModelAdmission) -> ShortText:
            assert await admit()
            model_calls.append(item.text)
            return ShortText(title=item.title, text=_BODY)

    async def model_response(_self: OpenAIResponses, **parameters: Any) -> ResponsesResult:
        assert parameters["schema_name"] == "publication_short_text_v1"
        assert parameters["web_search"] is False
        data = json.loads(parameters["input_text"])
        assert parameters["wait_for_result"] is True
        assert data["excess"] == data["used"] - 280 > 0
        assert data["maximum"] == 280 and data["unit"] == "weighted"
        assert data["language"] == "ru" and data["rendered"].startswith("Результат")
        model_calls.append(data["text"])
        return ResponsesResult(
            parameters["model"], {"title": "Результат", "text": _BODY}, 18, 5, (), 0
        )

    if scenario == "model-proposal":
        monkeypatch.setattr(OpenAIResponses, "request_structured", model_response)

    async def upload(_self: XPublisher, image: DraftImageView) -> tuple[str, str]:
        assert image.media_type == "image/jpeg"
        return "8877", "3_8877"

    monkeypatch.setattr(XPublisher, "_upload_photo", upload)
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        image_storage=ImageStorageFixture(),
        shortening_provider=Shortener()
        if scenario in {"confirmed", "lost-create-response"}
        else None,
        openai_settings=OpenAISettings(api_key=SecretStr("fixture-shortening"))
        if scenario == "model-proposal"
        else None,
        inbound_settings=InboundSettings(tick_secret=SecretStr(_TICK_SECRET), tick_max_jobs=1),
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        catalog = (await client.get("/api/v1/channels/adapters")).json()
        rule = next(item for item in catalog if item["key"] == "x")
        assert {"field": "text", "maximum": 280, "unit": "weighted"} in rule["text_limits"]
        platform = await _register(
            client,
            {
                "name": "Публичный аккаунт",
                "credentials": credentials,
                "destinations": [
                    {"language": "ru", "url": _DESTINATION},
                    {"language": "en", "enabled": False},
                    {"language": "sr-Latn", "enabled": False},
                ],
            },
        )
        assert platform["adapter"] == "x"
        assert credentials["access_token"] not in json.dumps(platform)
        destination = next(item for item in platform["destinations"] if item["language"] == "ru")
        route_path = f"/api/v1/channels/control-routes/{destination['control_route_id']}"
        await _tick(client)
        route = (await client.get(route_path)).json()
        assert route["qualified_at"] is None and not posts
        control = {
            "expected_route_token": route["route_token"],
            "scheduled_at": None
            if scenario == "confirmed"
            else (utc_now() - timedelta(seconds=1)).isoformat(),
            "text": _CONTROL,
        }
        invalid = await client.post(
            route_path + "/approvals", headers=csrf(client), json={**control, "text": "a" * 281}
        )
        assert invalid.status_code == 422 and not posts
        approval = await client.post(route_path + "/approvals", json=control, headers=csrf(client))
        assert approval.status_code == 200, approval.text
        if scenario == "confirmed":
            replay = await client.post(
                route_path + "/approvals", json=control, headers=csrf(client)
            )
            assert replay.status_code == 200 and replay.json()["id"] == approval.json()["id"]
        else:
            await _tick(client)
            assert (await client.get(route_path)).json()["qualified_at"] is None
            await _tick(client)
        assert (await client.get(route_path)).json()["qualified_at"]
        assert [text for text, _ in posts.values()] == [_CONTROL]

        material = await client.post(
            "/api/v1/content",
            headers=csrf(client),
            json={
                "language": "ru",
                "title": "Результат",
                "text": (_BODY + " ") * 12
                if scenario in {"edited-in-bot", "model-proposal"}
                else _BODY,
                "author_approved": True,
            },
        )
        assert material.status_code == 201, material.text
        draft_id = material.json()["id"]
        base = f"/api/v1/content/{draft_id}"
        languages = await client.put(
            base + "/release-languages",
            headers=csrf(client),
            json={"version": material.json()["version"], "languages": ["ru"]},
        )
        assert languages.status_code == 200, languages.text
        photo = await _upload(
            client,
            base,
            csrf(client),
            _jpeg(),
            languages.json()["version"],
            media_type="image/jpeg",
        )
        assert photo.status_code == 200, photo.text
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
        endpoint = f"/api/v1/approvals/{draft_id}"
        selected = {destination["id"]: destination["control_route_id"]}
        choose_explicit = {
            "expected_version": 0,
            "platform_names": [platform["name"]],
            "automatic_routes": selected,
        }
        if scenario == "edited-in-bot":
            before = (await client.get(endpoint)).json()
            assert [v["route_id"] for v in before["available_automatic_routes"]] == list(
                selected.values()
            )
            response = await client.put(
                endpoint + "/destinations", json=choose_explicit, headers=csrf(client)
            )
            assert response.status_code == 200, response.text
            preview = response.json()
            assert preview["selected_automatic_routes"] == selected
            assert preview["blocker"] == "automatic_route_unavailable"
        else:
            preview = await _choose(client, draft_id, 0, [platform["name"]])
        if scenario == "model-proposal":
            endpoint = f"/api/v1/approvals/{draft_id}"
            [original] = preview["destination_texts"]
            assert original["state"] == "over_limit"
            for _ in range(3):
                await _tick(client)
            preview = (await client.get(endpoint)).json()
            [proposed] = preview["destination_texts"]
            assert model_calls == [original["text"]]
            assert (
                proposed["state"] == "proposed" and proposed["rendered"] == f"Результат\n\n{_BODY}"
            )
            assert len(posts) == 1
            assert preview["languages"]["ru"]["text"] == original["text"]
            approval_body = {k: proposed[k] for k in ("title", "text", "fingerprint")}
            variant_path = f"{endpoint}/variants/{destination['id']}"
            await _actor(client, "reviewer", "editor")
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="https://editorial.test"
            ) as other:
                await login(other, "reviewer", _AUTHOR_PASSWORD)
                workspace = str(uuid4())
                lock = await client.put(
                    base + "/review-session", headers=csrf(client), json={"workspace_id": workspace}
                )
                assert lock.status_code == 200 and lock.json()["acquired"]
                locked = await other.post(variant_path, headers=csrf(other), json=approval_body)
                assert locked.status_code == 409 and "owner" in locked.json()["detail"]
                unlocked = await client.delete(
                    base + "/review-session",
                    headers=csrf(client),
                    params={"workspace_id": workspace},
                )
                assert unlocked.status_code == 204
                votes = await asyncio.gather(
                    client.post(variant_path, headers=csrf(client), json=approval_body),
                    other.post(
                        variant_path,
                        headers=csrf(other),
                        json={**approval_body, "text": _BODY + " Проверено."},
                    ),
                )
                assert sorted(vote.status_code for vote in votes) == [200, 409]
                winner = next(vote.json() for vote in votes if vote.status_code == 200)
                assert winner["state"] == "approved"
                expected_body = winner["text"]
            preview = (await client.get(endpoint)).json()
        if scenario == "edited-in-bot":
            [original] = preview["destination_texts"]
            assert original["state"] == "over_limit"
            chat = EditorChat(client)
            drafts = await chat.type("/drafts", user=_TELEGRAM_USER)
            title = next(label for label in _bot_buttons(drafts) if label.startswith("Результат"))
            card = await chat.press(drafts, title, user=_TELEGRAM_USER)
            release = await chat.press(card, "Подготовить выпуск", user=_TELEGRAM_USER)
            options = await chat.press(release, "Текст по площадкам", user=_TELEGRAM_USER)
            platform_label = next(
                label for label in _bot_buttons(options) if label.startswith(platform["name"])
            )
            variant = await chat.press(options, platform_label, user=_TELEGRAM_USER)
            assert "Текст превышает лимит" in variant["text"]
            assert "Согласовать вариант" not in _bot_buttons(variant)
            await chat.press(variant, "Изменить текст", user=_TELEGRAM_USER)
            candidate = await chat.type(_BODY + " Ещё правим.", user=_TELEGRAM_USER)
            assert "Нужно согласовать" in candidate["text"]
            await chat.press(candidate, "Изменить текст", user=_TELEGRAM_USER)
            updated = await chat.type(_BODY, user=_TELEGRAM_USER)
            stale = await chat.press(candidate, "Согласовать вариант", user=_TELEGRAM_USER)
            assert "устарела" in stale["text"]
            before = (await client.get(f"/api/v1/approvals/{draft_id}")).json()["destination_texts"]
            assert before == [original]
            confirmed = await chat.press(updated, "Согласовать вариант", user=_TELEGRAM_USER)
            assert "согласован" in confirmed["text"]
            preview = (await client.get(f"/api/v1/approvals/{draft_id}")).json()
            [short] = preview["destination_texts"]
            assert short["state"] == "approved" and short["text"] == _BODY
            assert preview["languages"]["ru"]["text"] == original["text"]
        released = await client.post(
            f"/api/v1/approvals/{draft_id}",
            headers=csrf(client),
            json={"expected_preview_token": preview["preview_token"], "publish_now": True},
        )
        assert released.status_code == 200, released.text
        attempted_after = utc_now().replace(microsecond=0)
        for _ in range(3):
            await _tick(client)
        [delivery] = (await client.get(f"/api/v1/distribution/{draft_id}/automatic")).json()
        if scenario == "rate-limited":
            assert delivery["send_number"] == 1 and len(attempted) == 2 and len(posts) == 1
            async with database_sessions() as session:
                job = await session.scalar(
                    select(Job).where(
                        Job.kind == automatic_worker.AUTOMATIC_DELIVERY_KIND,
                        Job.idempotency_key == delivery["intent_id"],
                    )
                )
                assert job and job.available_at >= attempted_after + timedelta(hours=2)
            return
        assert delivery["attempt_state"] == (
            "unknown" if scenario == "lost-create-response" else "published"
        )
        assert delivery["destination_id"] == destination["id"]
        assert delivery["send_number"] == 1
        assert [text for text, _ in posts.values()] == [_CONTROL, f"Результат\n\n{expected_body}"]
        assert len(model_calls) == int(scenario == "model-proposal")
        if scenario == "model-proposal":
            with pytest.raises(AssertionError, match="Сохранённые варианты публикаций"):
                run_cli(migrated_schema, "alembic", "downgrade", "0062_development_daily_limit")
            assert (await client.get(endpoint)).json()["destination_texts"] == preview[
                "destination_texts"
            ]
        assert not wire.dials
        if scenario == "confirmed":
            waiting = await client.post(
                "/api/v1/content/external",
                headers=csrf(client),
                json={
                    "language": "en",
                    "material_language": "en",
                    "title": "A platform study",
                    "text": "Editorial research.",
                    "published_at": utc_now().isoformat(),
                    "url": "https://editorial.test/article",
                },
            )
            assert waiting.status_code == 201, waiting.text
            path = f"/api/v1/approvals/{waiting.json()['id']}"
            early = (await client.get(path)).json()
            assert not early["languages"]["ru"]["text"]
            assert [v["route_id"] for v in early["available_automatic_routes"]] == list(
                selected.values()
            )
            picked = await client.put(
                path + "/destinations", json=choose_explicit, headers=csrf(client)
            )
            assert (
                picked.status_code == 200 and picked.json()["selected_automatic_routes"] == selected
            ), picked.text
            assert not picked.json()["texts_ready"] and not picked.json()["destination_texts"]
