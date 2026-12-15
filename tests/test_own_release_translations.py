from collections.abc import AsyncIterator
from datetime import datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from test_development_release import _dispatch_due_publications
from test_editorial_images import ImageStorageFixture
from test_editorial_translation import (
    TranslationFixture,
    _accept_original,
    _approve_original,
    _jobs_for,
    _process,
)
from test_inbound import NOW, TICK_SECRET, _tick_headers
from test_publication_targets import (
    PUBLICATION_FIXTURE_KEY,
    PublicationFixturePublisher,
    Sessions,
    _choose,
    _platform,
    _qualify_fixture_routes,
    _register,
    _release_photo,
)
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.translation import build_translation_handler
from aelev_media_engine.editorial.translation_jobs import TRANSLATION_KIND
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.jobs import enqueue, utc_now
from aelev_media_engine.publication import automatic_worker
from aelev_media_engine.worker import run_batch

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("daily_backup_done")]
_ZONE = ZoneInfo("Europe/Belgrade")
type ReleaseFixture = tuple[AsyncClient, TranslationFixture, PublicationFixturePublisher]


@pytest.fixture
async def release_client(
    migrated_schema: Settings, database_sessions: Sessions
) -> AsyncIterator[ReleaseFixture]:
    translator = TranslationFixture()
    publisher = PublicationFixturePublisher()
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        translation_provider=translator,
        image_storage=ImageStorageFixture(),
        inbound_settings=InboundSettings(tick_secret=SecretStr(TICK_SECRET)),
        automatic_adapters={PUBLICATION_FIXTURE_KEY: publisher},
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        platform = await _register(client, _platform("Площадка", "release"))
        await _qualify_fixture_routes(database_sessions, platform)
        quota = await client.put(
            "/api/v1/distribution/external-quota",
            headers=csrf(client),
            json={"daily_limit": 3, "timezone": _ZONE.key},
        )
        assert quota.is_success, quota.text
        yield client, translator, publisher


async def _prepare_post(
    client: AsyncClient, sessions: Sessions, *, author_approved: bool = True
) -> str:
    created = await client.post(
        "/api/v1/content",
        headers=csrf(client),
        json={"language": "ru", "text": "Исследование рынка.", "author_approved": author_approved},
    )
    assert created.status_code == 201, created.text
    draft_id = str(created.json()["id"])
    path = f"/api/v1/content/{draft_id}"
    before = (await client.get(f"/api/v1/approvals/{draft_id}")).json()
    assert not before["own_release_ready"]
    attempted = await client.post(
        f"/api/v1/approvals/{draft_id}",
        headers=csrf(client),
        json={"expected_preview_token": before["preview_token"]},
    )
    assert attempted.status_code == 409
    assert await _jobs_for(sessions, draft_id) == []
    await _release_photo(client, sessions, draft_id)
    if author_approved:
        await _approve_original(client, path)
    else:
        await _accept_original(client, sessions, path)
    assert await _jobs_for(sessions, draft_id) == []
    chosen = await client.put(
        path + "/release-languages", headers=csrf(client), json={"version": 2, "languages": ["en"]}
    )
    assert chosen.status_code == 200, chosen.text
    assert await _jobs_for(sessions, draft_id) == []
    return draft_id


@pytest.mark.parametrize("author_approved", [True, False], ids=["editor", "api"])
async def test_publish_now_requests_only_selected_translation(
    release_client: ReleaseFixture, database_sessions: Sessions, author_approved: bool
) -> None:
    client, translator, publisher = release_client
    draft_id = await _prepare_post(client, database_sessions, author_approved=author_approved)
    preview = await _choose(client, draft_id, 0, ["Площадка"])
    path = f"/api/v1/approvals/{draft_id}"
    assert preview["own_release_ready"] and preview["own_immediate_available"]
    assert not preview["texts_ready"]
    assert await _jobs_for(database_sessions, draft_id) == []
    request = {"expected_preview_token": preview["preview_token"], "publish_now": True}
    for _ in range(2):
        result = await client.post(path, headers=csrf(client), json=request)
        assert result.is_success, result.text
        assert result.json()["publish_now"]
    jobs = await _jobs_for(database_sessions, draft_id)
    assert [job.payload["target_language"] for job in jobs] == ["en"]
    assert not publisher.sent
    await _process(client)
    assert not publisher.sent
    # The publisher acknowledges receipt. The worker schedules a separate status lookup.
    for _ in range(3):
        sent = len(publisher.sent)
        drift = int(utc_now().timestamp()) - int(NOW.timestamp())
        tick = await client.post("/internal/tick", headers=_tick_headers(str(uuid4()), drift=drift))
        assert tick.is_success, tick.text
        assert tick.json()["failed"] == len(publisher.sent) - sent, tick.text
    assert [item.target_language for item in translator.requests] == ["en"]
    if author_approved:
        assert [item.text for item in publisher.sent] == ["Market research."]
        final = (await client.get(path)).json()["approval"]
        assert final["current"]
        repeated = await client.post(path, headers=csrf(client), json=request)
        assert repeated.is_success, repeated.text
        assert repeated.json()["id"] == final["id"]
        assert len(publisher.sent) == 1 and len(translator.requests) == 1
    else:
        assert not publisher.sent  # This API mode requires a fact check for each translation.


@pytest.mark.parametrize("has_platform", [True, False], ids=["scheduled", "awaiting-platform"])
async def test_queue_requests_selected_translation_and_respects_date_and_destination(
    release_client: ReleaseFixture,
    database_sessions: Sessions,
    has_platform: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, translator, publisher = release_client
    draft_id = await _prepare_post(client, database_sessions)
    path = f"/api/v1/approvals/{draft_id}"
    preview = (
        await _choose(client, draft_id, 0, ["Площадка"])
        if has_platform
        else (await client.get(path)).json()
    )
    slot_day = utc_now().astimezone(_ZONE).date() + timedelta(days=9)
    slot = datetime.combine(slot_day, time(15), _ZONE)
    request = {"expected_preview_token": preview["preview_token"], "scheduled_at": slot.isoformat()}
    for _ in range(2):
        result = await client.post(path, headers=csrf(client), json=request)
        assert result.is_success, result.text
        release = result.json()
        assert not release["publish_now"]
        assert datetime.fromisoformat(release["scheduled_at"]) == slot
    [platform] = (await client.get("/api/v1/channels")).json()

    async def check_plan(*, preparing: bool) -> None:
        result = await client.get(
            "/api/v1/content/media-plan", params={"platform_id": platform["id"]}
        )
        assert result.is_success, result.text
        entries = [
            entry
            for day in result.json()["days"]
            for entry in day["entries"]
            if entry["draft_id"] == draft_id
        ]
        if has_platform:
            [entry] = entries
            assert datetime.fromisoformat(entry["scheduled_at"]) == slot
            assert (entry["blocker"] == "preparing_texts") is preparing
            assert (entry["approval_id"] is None) is preparing
        else:
            assert entries == []

    await check_plan(preparing=True)
    jobs = await _jobs_for(database_sessions, draft_id)
    assert [job.payload["target_language"] for job in jobs] == ["en"]
    assert not publisher.sent
    for _ in range(3):
        await _process(client)
    assert [item.target_language for item in translator.requests] == ["en"]
    assert not publisher.sent
    schedule = await client.get(f"/api/v1/distribution/{draft_id}/schedule")
    assert schedule.is_success, schedule.text
    assert datetime.fromisoformat(schedule.json()["scheduled_at"]) == slot
    await check_plan(preparing=False)
    now = slot - timedelta(seconds=1)
    monkeypatch.setattr(automatic_worker, "utc_now", lambda: now)
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert not publisher.sent
    now = slot + timedelta(seconds=1)
    await _dispatch_due_publications(database_sessions, publisher, now)
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert [item.text for item in publisher.sent] == (["Market research."] if has_platform else [])


async def test_changing_languages_after_request_requires_new_publication_command(
    release_client: ReleaseFixture, database_sessions: Sessions
) -> None:
    client, translator, publisher = release_client
    draft_id = await _prepare_post(client, database_sessions)
    preview = await _choose(client, draft_id, 0, ["Площадка"])
    path = f"/api/v1/approvals/{draft_id}"
    response = await client.post(
        path, headers=csrf(client), json={"expected_preview_token": preview["preview_token"]}
    )
    assert response.is_success, response.text
    listing = "/api/v1/content?source_group=own&release_approved=false&include_total=true"
    pending = await client.get(listing)
    assert pending.headers["X-Total-Count"] == "0" and pending.json() == []
    draft_path = f"/api/v1/content/{draft_id}"
    draft = (await client.get(draft_path)).json()
    changed = await client.put(
        draft_path + "/release-languages",
        headers=csrf(client),
        json={"version": draft["version"], "languages": ["sr-Latn"]},
    )
    assert changed.is_success, changed.text
    outdated = await client.get(listing)
    assert outdated.headers["X-Total-Count"] == "1"
    assert [row["id"] for row in outdated.json()] == [draft_id]
    await _process(client)
    assert not translator.requests and not publisher.sent
    preview = (await client.get(path)).json()
    response = await client.post(
        path, headers=csrf(client), json={"expected_preview_token": preview["preview_token"]}
    )
    assert response.is_success, response.text
    await _process(client)
    assert [item.target_language for item in translator.requests] == ["sr-Latn"]


async def test_pre_upgrade_translation_job_cannot_use_a_new_release_request(
    release_client: ReleaseFixture, database_sessions: Sessions
) -> None:
    client, translator, publisher = release_client
    draft_id = await _prepare_post(client, database_sessions)
    path = f"/api/v1/approvals/{draft_id}"
    snapshot = (await client.get(f"/api/v1/content/{draft_id}/review")).json()
    review_id = snapshot["original_decision"]["id"]
    revision_id = snapshot["languages"]["ru"]["revision_id"]
    async with database_sessions.begin() as session:
        old_job = await enqueue(
            session,
            kind=TRANSLATION_KIND,
            idempotency_key=f"v2:{review_id}:{revision_id}:en",
            payload={
                "draft_id": draft_id,
                "schema_version": 2,
                "approval_id": review_id,
                "target_language": "en",
                "original_revision_id": revision_id,
                "expected_target_revision_id": None,
            },
            now=utc_now(),
        )
    preview = (await client.get(path)).json()
    result = await client.post(
        path, headers=csrf(client), json={"expected_preview_token": preview["preview_token"]}
    )
    assert result.is_success, result.text
    processed = await run_batch(
        database_sessions,
        {TRANSLATION_KIND: build_translation_handler(translator)},
        job_ids=[old_job.id],
    )
    assert processed.succeeded == 1 and not translator.requests
    await _process(client)
    assert [item.target_language for item in translator.requests] == ["en"]
    assert not publisher.sent


async def test_own_languages_and_platforms_saved_together(
    release_client: ReleaseFixture, database_sessions: Sessions
) -> None:
    client, _, _ = release_client
    draft_id = await _prepare_post(client, database_sessions)
    content = f"/api/v1/content/{draft_id}"
    path = f"/api/v1/approvals/{draft_id}"
    draft = (await client.get(content)).json()
    before = (await client.get(path)).json()
    request = {
        "expected_version": before["selection_version"],
        "own_languages": {"version": draft["version"], "languages": ["ru"]},
        "platform_names": ["Площадка"],
    }
    duplicate = await client.put(
        path + "/destinations",
        headers=csrf(client),
        json=request | {"release_languages": request["own_languages"]},
    )
    assert duplicate.status_code == 422, duplicate.text
    for invalid in (
        {"platform_names": ["Нет такой площадки"]},
        {"own_languages": {"version": draft["version"] + 1, "languages": ["ru"]}},
    ):
        failed = await client.put(
            path + "/destinations", headers=csrf(client), json=request | invalid
        )
        assert failed.status_code == 409, failed.text
        unchanged = (await client.get(content)).json()
        assert unchanged["version"] == draft["version"]
        assert unchanged["release_languages"] == ["en"]
        assert (await client.get(path)).json()["selection_version"] == before["selection_version"]

    saved = await client.put(path + "/destinations", headers=csrf(client), json=request)
    assert saved.status_code == 200, saved.text
    preview = saved.json()
    assert preview["selected_platform_names"] == ["Площадка"]
    assert preview["own_release_ready"] and preview["own_immediate_available"]
    assert (await client.get(content)).json()["release_languages"] == ["ru"]
    assert await _jobs_for(database_sessions, draft_id) == []
