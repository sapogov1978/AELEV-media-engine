from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from conftest import run_cli
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_development_release import _dispatch_due_publications
from test_editorial_images import ImageStorageFixture, _jpeg, _upload
from test_editorial_translation import TranslationFixture, _approve_original
from test_external_egress import Wire
from test_external_egress import wire as wire
from test_publication_targets import (
    PUBLICATION_FIXTURE_KEY,
    PublicationFixturePublisher,
    Sessions,
    _approve_texts,
    _choose,
    _confirm,
    _new_draft,
    _platform,
    _qualify_fixture_routes,
    _register,
)
from test_publication_targets import (
    publication_client as publication_client,
)
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login
from test_telegram_publication_runtime import vault_settings as vault_settings
from test_x_release import _CONTROL, _response

from aelev_media_engine import jobs
from aelev_media_engine.adapters.x import account
from aelev_media_engine.adapters.x.metrics import XMetrics
from aelev_media_engine.adapters.x.publisher import XPublisher
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.image_api import DraftImageView
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import automatic_worker, control_worker
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.control_transport import ControlObservation
from aelev_media_engine.publication.models import Platform
from aelev_media_engine.security.egress import ExternalResponse

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("daily_backup_done")]


@pytest.mark.parametrize("credential_mode", ["shared", "separate"])
@pytest.mark.parametrize("needs_translation", [False, True], ids=["ready", "translation-pending"])
@pytest.mark.parametrize(
    "changed_account", [False, True], ids=["same-account", "different-account"]
)
async def test_queued_own_post_waits_for_qualified_x_account(
    migrated_schema: Settings,
    vault_settings: None,
    wire: Wire,
    monkeypatch: pytest.MonkeyPatch,
    credential_mode: str,
    needs_translation: bool,
    changed_account: bool,
) -> None:
    original_account = "example_editor"
    handle = "other_editor" if changed_account else original_account
    posts: dict[str, tuple[str, datetime]] = {}
    translator = TranslationFixture()

    async def identity(_token: SecretStr) -> tuple[str, str]:
        return "1001", handle

    async def create(
        _self: XPublisher, text: str, media_id: str | None, *, attempt_id: UUID
    ) -> ExternalResponse:
        post = str(len(posts) + 2000)
        posts[post] = (text, utc_now())
        return _response(201, {"id": post, "text": text})

    async def read(_self: XPublisher, post: str) -> ExternalResponse:
        text, created = posts[post]
        return _response(
            200,
            {
                "id": post,
                "text": text,
                "author_id": "1001",
                "created_at": created.isoformat(),
                "attachments": {"media_keys": [] if text == _CONTROL else ["3_8877"]},
            },
        )

    async def metrics(_self: XMetrics, _account: account.XAccount, path: str) -> dict[str, Any]:
        return {"id": "1001", "public_metrics": {}}

    async def upload(_self: XPublisher, image: DraftImageView) -> tuple[str, str]:
        assert image.media_type == "image/jpeg"
        return "8877", "3_8877"

    monkeypatch.setattr(XPublisher, "_upload_photo", upload)
    monkeypatch.setattr(account, "authenticated_user", identity)
    monkeypatch.setattr(XPublisher, "_create_post", create)
    monkeypatch.setattr(XPublisher, "_get_post", read)
    monkeypatch.setattr(XMetrics, "_read", metrics)
    monkeypatch.setattr(jobs, "retry_delay", lambda _attempt: timedelta(0))
    monkeypatch.setattr(control_worker, "_RECONCILE_DELAY", timedelta(0))
    monkeypatch.setattr(automatic_worker, "_RECONCILE_DELAY", timedelta(0))
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        image_storage=ImageStorageFixture(),
        translation_provider=translator,
        inbound_settings=InboundSettings(tick_secret=SecretStr(_TICK_SECRET)),
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        destinations: list[dict[str, Any]] = [
            {"language": "en", "url": f"https://x.com/{original_account}"},
            {"language": "ru", "enabled": False},
            {"language": "sr-Latn", "enabled": False},
        ]
        platform = await _register(
            client, {"name": "X", "credential_mode": credential_mode, "destinations": destinations}
        )
        original_text = "Исследование рынка." if needs_translation else "Market research."
        created = await client.post(
            "/api/v1/content",
            headers=csrf(client),
            json={
                "language": "ru" if needs_translation else "en",
                "author_approved": True,
                "text": original_text,
            },
        )
        assert created.status_code == 201, created.text
        draft_id = created.json()["id"]
        content = f"/api/v1/content/{draft_id}"
        approval_path = f"/api/v1/approvals/{draft_id}"
        photo = await _upload(
            client,
            content,
            csrf(client),
            _jpeg(),
            created.json()["version"],
            media_type="image/jpeg",
        )
        assert photo.status_code == 200, photo.text
        await _approve_original(client, content)
        languages = await client.put(
            content + "/release-languages",
            headers=csrf(client),
            json={"version": photo.json()["version"], "languages": ["en"]},
        )
        assert languages.status_code == 200, languages.text
        preview = await _choose(client, draft_id, 0, ["X"])
        queued = await client.post(
            approval_path,
            headers=csrf(client),
            json={"expected_preview_token": preview["preview_token"]},
        )
        assert queued.status_code == 200, queued.text
        if needs_translation:
            assert queued.json()["publish_now"] is False
        else:
            assert queued.json()["targets"][0].get("route_id") is None
            await _tick(client)

        if needs_translation and not changed_account and credential_mode == "shared":
            # На предыдущей схеме ожидающая заявка и задача содержат тот же исходный отпечаток.
            run_cli(migrated_schema, "alembic", "downgrade", "0065_own_draft_removal")
            run_cli(migrated_schema, "alembic", "upgrade", "head")

        # Сохраняем доступ через API управления площадкой.
        destinations[0] = {"language": "en", "url": f"https://x.com/{handle}"}
        setup: dict[str, Any] = {
            "expected_version": platform["version"],
            "name": "X",
            "destinations": destinations,
            "credential_mode": credential_mode,
        }
        credentials = {
            "access_token": "fixture-only",
            "refresh_token": "fixture-refresh",
            "client_id": "fixture-client",
        }
        if credential_mode == "shared":
            setup["credentials"] = credentials
        else:
            destinations[0]["credentials"] = credentials
        configured = await client.put(
            f"/api/v1/channels/{platform['id']}", headers=csrf(client), json=setup
        )
        assert configured.status_code == 200, configured.text
        channel = next(
            item for item in configured.json()["destinations"] if item["language"] == "en"
        )
        control_path = f"/api/v1/channels/control-routes/{channel['control_route_id']}"
        current = (await client.get(approval_path)).json()
        if needs_translation:
            assert (current["own_release"] is None) is changed_account
        else:
            assert current["approval"]["current"] is not changed_account
        for _ in range(3):
            await _tick(client)
        assert not posts
        route = (await client.get(control_path)).json()
        assert route["qualified_at"] is None
        control = await client.post(
            control_path + "/approvals",
            headers=csrf(client),
            json={
                "expected_route_token": route["route_token"],
                "scheduled_at": (utc_now() - timedelta(seconds=1)).isoformat(),
                "text": _CONTROL,
            },
        )
        assert control.status_code == 200, control.text
        for _ in range(6):
            await _tick(client)
        assert (await client.get(control_path)).json()["qualified_at"]
        assert [text for text, _ in posts.values()] == (
            [_CONTROL] if changed_account else [_CONTROL, "Market research."]
        )
        deliveries = (await client.get(f"/api/v1/distribution/{draft_id}/automatic")).json()
        assert bool(deliveries) is not changed_account
        if deliveries:
            [delivery] = deliveries
            assert (
                delivery["destination_id"] == channel["id"]
                and delivery["attempt_state"] == "published"
            )
        assert len(translator.requests) == int(needs_translation and not changed_account)
        assert not wire.dials


@pytest.mark.parametrize("explicit", [False, True], ids=["automatic", "pinned"])
@pytest.mark.parametrize("previous_rotations", [0, 1], ids=["old-snapshot", "new-snapshot"])
@pytest.mark.parametrize("refused", [False, True], ids=["unstarted", "refused"])
async def test_queued_own_post_rebinds_only_implicit_routes_after_key_rotation(
    publication_client: AsyncClient,
    database_sessions: Sessions,
    explicit: bool,
    previous_rotations: int,
    refused: bool,
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    inputs = _platform("Площадка редакции", "rotating")
    for item in inputs["destinations"]:
        if item["language"] != "en":
            item["enabled"] = False
    platform = await _register(client, inputs)
    platform_id = UUID(platform["id"])
    if previous_rotations:
        async with database_sessions.begin() as session:
            value = await session.get_one(Platform, platform_id)
            value.version += previous_rotations
            value.access_only_updates += previous_rotations
    [(destination, old_route)] = (
        await _qualify_fixture_routes(database_sessions, platform)
    ).items()
    draft_id = await _new_draft(client, "Проверка ротации токена.")
    await _approve_texts(client, database_sessions, draft_id)
    path = f"/api/v1/approvals/{draft_id}"
    selected = await client.put(
        path + "/destinations",
        headers=csrf(client),
        json={
            "expected_version": 0,
            "platform_names": [platform["name"]],
            "automatic_routes": {destination: str(old_route)} if explicit else {},
        },
    )
    assert selected.status_code == 200, selected.text
    approval = await _confirm(client, draft_id, selected.json()["preview_token"])
    [saved] = approval["targets"]
    assert saved["route_id"] == str(old_route)
    assert ("destination_version" in saved) == bool(previous_rotations)
    if refused:

        class RevokedCredentials(PublicationFixturePublisher):
            async def publish(self, request: AutomaticDeliveryRequest) -> ControlObservation:
                self.sent.append(request)
                return ControlObservation(
                    state="absent",
                    rejection="authentication",
                    attempt_id=request.attempt_id,
                    destination_url=request.destination_url,
                )

        revoked = RevokedCredentials()
        await _dispatch_due_publications(database_sessions, revoked, utc_now())
        assert [item.route_id for item in revoked.sent] == [old_route]
        retry = f"/api/v1/distribution/platforms/{platform_id}/retry-rejected"
        assert (await client.post(retry, headers=csrf(client))).json() == 1
    async with database_sessions.begin() as session:
        value = await session.get_one(Platform, platform_id)
        value.version += 1
        value.access_only_updates += 1
        await session.flush()
        route = await propose_control_route(
            session,
            UUID(destination),
            adapter_key=PUBLICATION_FIXTURE_KEY,
            credential_ref=f"fixture:{destination}",
            now=utc_now(),
        )
    publisher = PublicationFixturePublisher()
    await _dispatch_due_publications(database_sessions, publisher, utc_now())
    assert not publisher.sent
    async with database_sessions.begin() as session:
        (await session.get_one(ControlRoute, route.id)).qualified_at = utc_now()
    current = (await client.get(path)).json()
    assert current["approval"]["id"] == approval["id"] and current["approval"]["current"]
    assert current["approval"]["targets"] == approval["targets"]
    await _dispatch_due_publications(database_sessions, publisher, utc_now())
    assert [s.route_id for s in publisher.sent] == ([] if explicit else [route.id])
