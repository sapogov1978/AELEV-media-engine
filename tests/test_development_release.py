import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, cast
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from conftest import editor_principal, run_cli
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from test_development_news import _EFFECT, _IMPACT, _TECHNICAL, _event, _Provider, _source
from test_publication_targets import (
    PUBLICATION_FIXTURE_KEY,
    PublicationFixturePublisher,
    Sessions,
    _approve_texts,
    _confirm,
    _platform,
    _qualify_fixture_routes,
    _register,
)
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.analytics.history import materialize_publication
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.development_news import (
    DEVELOPMENT_NEWS_KIND,
    DevelopmentProposal,
    build_development_news_handler,
)
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import Lease, utc_now
from aelev_media_engine.publication import automatic_worker, media_plan
from aelev_media_engine.publication.automatic_admission import admit_automatic_delivery
from aelev_media_engine.publication.automatic_schedule import enqueue_due_automatic_deliveries
from aelev_media_engine.publication.automatic_worker import (
    AUTOMATIC_DELIVERY_KIND,
    build_automatic_delivery_handler,
)
from aelev_media_engine.publication.models import DevelopmentRelease
from aelev_media_engine.scheduling import schedule_for
from aelev_media_engine.sources.schemas import SourceImportBatch
from aelev_media_engine.sources.service import (
    SOURCE_REVISION_KIND,
    active_development_sources,
    import_source_batch,
    prepare_source_revision,
)
from aelev_media_engine.worker import Handler, PreparedHandler, run_batch

pytestmark = pytest.mark.postgres


@pytest.fixture
async def development_publication(
    migrated_schema: Settings,
) -> AsyncIterator[tuple[AsyncClient, PublicationFixturePublisher]]:
    publisher = PublicationFixturePublisher()
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        control_adapters={},
        automatic_adapters={PUBLICATION_FIXTURE_KEY: publisher},
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        yield client, publisher


async def _dispatch_due_publications(
    sessions: Sessions, publisher: PublicationFixturePublisher, now: datetime, *, max_jobs: int = 60
) -> None:
    handler = build_automatic_delivery_handler(
        {PUBLICATION_FIXTURE_KEY: publisher}, admit=admit_automatic_delivery
    )
    result = await run_batch(
        sessions,
        {AUTOMATIC_DELIVERY_KIND: handler},
        max_jobs=max_jobs,
        max_seconds=120,
        clock=lambda: now,
        schedule_due=partial(
            enqueue_due_automatic_deliveries, adapter_keys=frozenset({PUBLICATION_FIXTURE_KEY})
        ),
    )
    assert not result.timed_out


async def _draft_news(client: AsyncClient, revision_id: UUID) -> str:
    response = await client.post(
        "/api/v1/content/from-source",
        headers=csrf(client),
        json={
            "source_revision_id": str(revision_id),
            "language": "ru",
            "title": "Очередь выдерживает перезапуск",
            "text": _EFFECT,
            "reader_impact": _IMPACT,
        },
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def prepare_channel_selection_draft(client: AsyncClient, sessions: Sessions) -> str:
    editor = await editor_principal(client, sessions)
    async with sessions.begin() as session:
        source = await _source(session, editor, 0)
        batch = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(_event(source, _EFFECT, days_ago=2, name="event"),),
                advance_cursor=True,
                next_cursor="done",
                initial_complete=True,
            ),
        )
    await run_batch(sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    return await _draft_news(client, batch.records[0].revision_id)


async def _schedule_news(
    client: AsyncClient,
    sessions: Sessions,
    revision_id: UUID,
    platform_name: str,
    *,
    historical_image: bool = False,
) -> str:
    draft_id = await _draft_news(client, revision_id)
    if historical_image:
        # Для проверки отката до 0060 требуется вложение без ссылки на общую обложку из 0078.
        from hashlib import sha256
        from uuid import uuid4

        from test_editorial_images import _jpeg

        from aelev_media_engine.editorial.models import Draft, DraftImage

        async with sessions.begin() as session:
            draft = await session.get_one(Draft, UUID(draft_id))
            draft.version += 1
            data = _jpeg()
            session.add(
                DraftImage(
                    id=uuid4(),
                    draft_id=draft.id,
                    author_id=draft.owner_id,
                    draft_version=draft.version,
                    active=True,
                    media_type="image/jpeg",
                    size=len(data),
                    sha256=sha256(data).hexdigest(),
                    created_at=utc_now(),
                )
            )
    await _approve_texts(client, sessions, draft_id)
    selected = (await client.get(f"/api/v1/approvals/{draft_id}")).json()
    assert platform_name in selected["selected_platform_names"]
    approved = await _confirm(client, draft_id, selected["preview_token"])
    base = f"/api/v1/distribution/{draft_id}"
    scheduled = await client.put(
        f"{base}/schedule", headers=csrf(client), json={"approval_id": approved["id"]}
    )
    assert scheduled.status_code == 200, scheduled.text
    assert scheduled.json()["scheduled_at"] is None
    return base + "/automatic"


async def test_post_columns_filter_sources_and_move_release_approvals(
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
    database_sessions: Sessions,
) -> None:
    client, _ = development_publication
    editor = await editor_principal(client, database_sessions)
    content = "/api/v1/content"
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 0)
        batch = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(_event(source, _EFFECT, days_ago=1, name="board-news"),),
            ),
        )
    await run_batch(database_sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    development = await _draft_news(client, batch.records[0].revision_id)
    outward = await client.post(
        content + "/external",
        headers=csrf(client),
        json={
            "language": "ru",
            "material_language": "en",
            "text": "Редактор проверил внешний материал.",
            "url": "https://original.test/research",
            "published_at": (utc_now() - timedelta(hours=1)).isoformat(),
        },
    )
    assert outward.status_code == 201, outward.text
    external = outward.json()["id"]
    own = await client.post(content, headers=csrf(client), json={"language": "ru", "text": _EFFECT})
    assert own.status_code == 201, own.text

    async def listing(group: str, approved: bool) -> list[str]:
        response = await client.get(
            content,
            params={"source_group": group, "release_approved": approved, "limit": 1},
        )
        assert response.status_code == 200, response.text
        return [item["id"] for item in response.json()]

    assert await listing("internal", False) == [development]
    assert await listing("external", False) == [external]
    assert await listing("external", True) == []

    await _approve_texts(client, database_sessions, external)
    assert await listing("external", False) == [external]
    preview = await client.get(f"/api/v1/approvals/{external}")
    assert preview.status_code == 200, preview.text
    approved = await _confirm(client, external, preview.json()["preview_token"])
    assert await listing("external", False) == []
    assert await listing("external", True) == [external]
    schedule = await client.get(f"/api/v1/distribution/{external}/schedule")
    assert schedule.status_code == 200 and schedule.json()["approval_id"] == approved["id"]

    current = await client.get(f"{content}/{external}")
    assert not current.json()["can_delete"]
    blocked = await client.delete(
        f"{content}/{external}", headers=csrf(client), params={"version": current.json()["version"]}
    )
    assert blocked.status_code == 409
    edited = await client.patch(
        f"{content}/{external}",
        headers=csrf(client),
        json={"version": current.json()["version"], "language": "ru", "text": "Новый комментарий."},
    )
    assert edited.status_code == 200, edited.text
    assert await listing("external", False) == [external]
    assert await listing("external", True) == []
    assert edited.json()["can_delete"]
    [row] = (await client.get(content, params={"source_group": "external"})).json()
    assert row["can_delete"]
    removed = await client.delete(
        f"{content}/{external}", headers=csrf(client), params={"version": row["version"]}
    )
    assert removed.status_code == 204
    assert await listing("external", False) == []


async def test_news_releases_from_one_repository_before_an_older_source_finishes(
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
    database_sessions: Sessions,
    migrated_schema: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, publisher = development_publication
    editor = await editor_principal(client, database_sessions)
    platform = await _register(client, _platform("Площадка редакции", "editorial"))
    await _qualify_fixture_routes(database_sessions, platform)
    async with database_sessions.begin() as session:
        ready = await _source(session, editor, 0)
        importing = await _source(session, editor, 1)
        first = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=ready.id,
                records=(_event(ready, _EFFECT, days_ago=2, name="first-event"),),
                next_cursor="complete",
                advance_cursor=True,
                initial_complete=True,
            ),
        )
        older = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=importing.id,
                records=(_event(importing, _EFFECT, days_ago=3, name="older-event"),),
            ),
        )
    await run_batch(database_sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    first_routes = await _schedule_news(
        client, database_sessions, first.records[0].revision_id, platform["name"]
    )
    older_routes = await _schedule_news(
        client, database_sessions, older.records[0].revision_id, platform["name"]
    )
    response = await client.get(
        "/api/v1/content/media-plan", params={"platform_id": platform["id"]}
    )
    assert response.status_code == 200, response.text
    plan = response.json()
    assert [
        (item["source_revision_id"], item["timing"])
        for day in plan["days"]
        for item in day["entries"]
    ] == [(str(first.records[0].revision_id), "forecast")]
    assert [(item["source_revision_id"], item["blocker"]) for item in plan["unscheduled"]] == [
        (str(older.records[0].revision_id), "development_import_pending")
    ]
    started_at = (
        utc_now()
        .astimezone(ZoneInfo("Europe/Belgrade"))
        .replace(hour=14, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )
    now = started_at
    for module in (automatic_worker, media_plan):
        monkeypatch.setattr(module, "utc_now", lambda: now)
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert len(publisher.sent) == 3
    assert all(
        item["attempt_state"] == "accepted" for item in (await client.get(first_routes)).json()
    )
    waiting = (await client.get(older_routes)).json()
    assert waiting == []

    async with database_sessions.begin() as session:
        await import_source_batch(
            session,
            SourceImportBatch(
                source_id=importing.id,
                records=(),
                next_cursor="complete",
                advance_cursor=True,
                initial_complete=True,
            ),
        )
    app = create_app(
        migrated_schema,
        control_adapters={},
        automatic_adapters={PUBLICATION_FIXTURE_KEY: publisher},
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url=str(client.base_url)) as restarted,
    ):
        await login(restarted, "owner", _OWNER_PASSWORD)
        now += timedelta(minutes=1)
        await _dispatch_due_publications(database_sessions, publisher, now)
        assert len(publisher.sent) == 3
        assert all(
            item["attempt_state"] == "published"
            for item in (await restarted.get(first_routes)).json()
        )
        assert all(
            item["attempt_id"] is None for item in (await restarted.get(older_routes)).json()
        )

        restored = await restarted.get(
            "/api/v1/content/media-plan", params={"platform_id": platform["id"]}
        )
        assert restored.status_code == 200, restored.text
        first_day, next_day, *_ = restored.json()["days"]
        assert first_day["development"] == {"limit": 1, "used": 1, "forecast": 0}
        assert next_day["development"] == {"limit": 1, "used": 0, "forecast": 1}
        assert first_day["entries"][0]["source_revision_id"] == str(first.records[0].revision_id)
        assert next_day["entries"][0]["source_revision_id"] == str(older.records[0].revision_id)

        now = started_at + timedelta(days=1)
        await _dispatch_due_publications(database_sessions, publisher, now)
        assert len(publisher.sent) == 6
        assert all(
            item["attempt_state"] == "accepted"
            for item in (await restarted.get(older_routes)).json()
        )
        restored = await restarted.get(
            "/api/v1/content/media-plan",
            params={"platform_id": platform["id"], "start_date": first_day["date"]},
        )
        assert restored.status_code == 200, restored.text
        assert [
            (entry["source_revision_id"], entry["timing"])
            for day in restored.json()["days"][:2]
            for entry in day["entries"]
        ] == [
            (str(first.records[0].revision_id), "started"),
            (str(older.records[0].revision_id), "started"),
        ]


async def test_news_release_uses_each_ready_source_and_reserves_one_material_per_day(
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, publisher = development_publication
    provider = _Provider()
    queue_url = "/api/v1/content/development"
    editor = await editor_principal(client, database_sessions)
    platform = await _register(client, _platform("Редакционная площадка", "editorial"))
    await _qualify_fixture_routes(database_sessions, platform)
    async with database_sessions.begin() as session:
        sources = [await _source(session, editor, index) for index in range(4)]
        revisions = []
        for index, (source, name) in enumerate(
            zip(sources, ("technical", "older", "first", "second"), strict=True)
        ):
            imported = await import_source_batch(
                session,
                SourceImportBatch(
                    source_id=source.id,
                    records=(
                        _event(
                            source,
                            _TECHNICAL if index == 0 else _EFFECT,
                            days_ago=40 - 10 * index,
                            name=name,
                        ),
                    ),
                    next_cursor="initial",
                    advance_cursor=True,
                    initial_complete=index != 2,
                ),
            )
            revisions.append(imported.records[0].revision_id)

    await run_batch(database_sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    async with database_sessions.begin() as session:
        newcomer = await _source(session, editor, 4)
        await import_source_batch(
            session,
            SourceImportBatch(
                source_id=newcomer.id,
                records=(_event(newcomer, _EFFECT, days_ago=60, name="partial-history"),),
                next_cursor="partial",
                advance_cursor=True,
            ),
        )
    first = await _schedule_news(client, database_sessions, revisions[2], platform["name"])
    second = await _schedule_news(client, database_sessions, revisions[3], platform["name"])
    now = (
        utc_now()
        .astimezone(ZoneInfo("Europe/Belgrade"))
        .replace(hour=14, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )
    for module in (automatic_worker, media_plan):
        monkeypatch.setattr(module, "utc_now", lambda: now)
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert not publisher.sent
    assert all(item["attempt_id"] is None for item in (await client.get(first)).json())
    incomplete_queue = (await client.get(queue_url)).json()
    assert incomplete_queue["history_ready"]
    assert incomplete_queue["blocked_by"]["source_revision_id"] == str(revisions[0])
    plan_url = f"/api/v1/content/media-plan?platform_id={platform['id']}"
    async with database_sessions.begin() as reader:
        await active_development_sources(reader)
        async with asyncio.timeout(5):
            response = await client.get(plan_url)
    assert response.status_code == 200, response.text
    incomplete_plan = response.json()
    assert {item["blocker"] for item in incomplete_plan["unscheduled"]} == {
        "development_import_pending",
        "development_head_pending",
    }

    async with database_sessions.begin() as session:
        await import_source_batch(
            session,
            SourceImportBatch(
                source_id=sources[2].id,
                records=(),
                expected_cursor="initial",
                next_cursor="complete",
                advance_cursor=True,
                initial_complete=True,
            ),
        )

    now += timedelta(minutes=1)
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert not publisher.sent
    before_screening = (await client.get(queue_url)).json()
    assert before_screening["history_ready"]
    assert before_screening["blocked_by"]["source_revision_id"] == str(revisions[0])
    assert before_screening["blocked_by"]["state"] == "preparation_pending"
    blocked_plan = (await client.get(plan_url)).json()
    assert {item["blocker"] for item in blocked_plan["unscheduled"]} == {"development_head_pending"}
    handlers = {DEVELOPMENT_NEWS_KIND: build_development_news_handler(provider)}
    await run_batch(database_sessions, handlers, schedule_due=schedule_for(handlers))
    proposals_url = "/api/v1/content/development-proposals"
    proposals = (await client.get(proposals_url)).json()
    assert [proposal["status"] for proposal in proposals] == ["skip"]
    assert len(provider.calls) == 1
    first_page = (await client.get(queue_url, params={"limit": 1})).json()
    assert [item["source_revision_id"] for item in first_page["items"]] == [str(revisions[0])]
    assert first_page["items"][0]["state"] == "filtered_out"
    assert first_page["blocked_by"]["source_revision_id"] == str(revisions[1])
    prepared = await client.post(
        proposals_url, headers=csrf(client), json={"source_revision_id": str(revisions[1])}
    )
    assert prepared.status_code == 202, prepared.text
    async with database_sessions.begin() as session:
        proposal = await session.get_one(DevelopmentProposal, UUID(prepared.json()["id"]))
        job = await session.get_one(Job, proposal.job_id)
        job.state = JobState.DEAD_LETTER
        job.attempts = job.max_attempts
    now += timedelta(minutes=1)
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert not publisher.sent
    failure = (await client.get(queue_url, params={"limit": 1, "offset": 1})).json()
    assert [failure["blocked_by"]] == failure["items"]
    assert failure["blocked_by"]["state"] == "preparation_failed"
    assert failure["blocked_by"]["title"] is None

    older_draft_id = await _draft_news(client, revisions[1])

    waiting = (await client.get(queue_url, params={"limit": 1})).json()
    assert waiting["items"][0]["draft_id"] is None
    assert waiting["blocked_by"]["draft_id"] == older_draft_id
    assert waiting["blocked_by"]["title"] == "Очередь выдерживает перезапуск"

    now += timedelta(minutes=1)
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert not publisher.sent
    review_url = f"/api/v1/content/{older_draft_id}/review"
    older = (await client.get(review_url)).json()
    rejected = await client.post(
        review_url,
        headers=csrf(client),
        json={
            "expected_version": older["version"],
            "expected_review_token": older["review_token"],
            "decision": "rejected",
            "reason": "Заметный эффект пока не подтверждён редакцией",
        },
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["original_decision"]["decision"] == "rejected"
    reviewed = (await client.get(queue_url)).json()
    assert reviewed["items"][1]["state"] == "rejected"
    assert reviewed["blocked_by"]["source_revision_id"] == str(revisions[2])

    first_day, second_day, *_ = (await client.get(plan_url)).json()["days"]
    assert first_day["development"] == {"limit": 1, "used": 0, "forecast": 1}
    assert second_day["development"] == {"limit": 1, "used": 0, "forecast": 1}
    assert first_day["entries"][0]["source_revision_id"] == str(revisions[2])
    assert second_day["entries"][0]["source_revision_id"] == str(revisions[3])

    now += timedelta(minutes=1)
    await asyncio.gather(
        _dispatch_due_publications(database_sessions, publisher, now),
        _dispatch_due_publications(database_sessions, publisher, now),
    )
    assert {request.language.value for request in publisher.sent} == {"en", "ru", "sr-Latn"}
    assert all(request.editorial_tag == "Development" for request in publisher.sent)
    assert len(publisher.sent) == 3
    assert all(item["attempt_state"] == "accepted" for item in (await client.get(first)).json())
    assert all(item["attempt_id"] is None for item in (await client.get(second)).json())
    release_queue = (await client.get(queue_url)).json()
    assert release_queue["items"][2]["state"] == "release_started"
    assert release_queue["items"][2]["title"] == "Очередь выдерживает перезапуск"
    assert release_queue["blocked_by"]["source_revision_id"] == str(revisions[3])
    first_day, second_day, *_ = (await client.get(plan_url)).json()["days"]
    assert first_day["development"] == {"limit": 1, "used": 1, "forecast": 0}
    assert first_day["entries"][0]["timing"] == "started"
    assert second_day["entries"][0]["timing"] == "forecast"

    now += timedelta(days=1)
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert len(publisher.sent) == 6
    assert all(item["attempt_state"] == "accepted" for item in (await client.get(second)).json())
    async with database_sessions() as session:
        recorded = await session.scalars(select(DevelopmentRelease.source_revision_id))
        assert set(recorded) == {revisions[2], revisions[3]}


async def test_new_platform_starts_history_and_existing_platform_continues(
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
    database_sessions: Sessions,
    migrated_schema: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, publisher = development_publication
    editor = await editor_principal(client, database_sessions)
    originals = []
    for slug in ("first", "second", "third"):
        platform = await _register(client, _platform(f"Площадка {slug}", slug))
        await _qualify_fixture_routes(database_sessions, platform)
        originals.append(platform["name"])
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 0)
        records = []
        for day in range(3):
            event = _event(source, _EFFECT, days_ago=100 - day, name=f"news-{day}")
            url = event.url.split("#")[0] + f"#L{10 + day}"
            records.append(event.model_copy(update={"url": url}))
        batch = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=tuple(records),
                advance_cursor=True,
                next_cursor="complete",
                initial_complete=True,
            ),
        )
    await run_batch(database_sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    drafts = []
    for record in batch.records:
        route = await _schedule_news(
            client, database_sessions, record.revision_id, originals[0], historical_image=True
        )
        drafts.append(route.split("/")[-2])

    now = (
        utc_now()
        .astimezone(ZoneInfo("Europe/Belgrade"))
        .replace(hour=14, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )
    for module in (automatic_worker, media_plan):
        monkeypatch.setattr(module, "utc_now", lambda: now)
    for day in range(2):
        await _dispatch_due_publications(database_sessions, publisher, now)
        assert len(publisher.sent) == (day + 1) * 9
        now += timedelta(days=1)

    # Состояние до миграции: записи выпуска и прежние попытки реальных адресатов.
    run_cli(migrated_schema, "alembic", "downgrade", "0060_telegram_form_sessions")
    run_cli(migrated_schema, "alembic", "upgrade", "head")
    new = await _register(client, _platform("Новая площадка", "new"))
    await _qualify_fixture_routes(database_sessions, new)
    preview_path = f"/api/v1/approvals/{drafts[0]}"
    preview = (await client.get(preview_path)).json()
    assert preview["approval"]["current"]
    assert set(preview["selected_platform_names"]) == set(originals) | {new["name"]}
    denied = await client.put(
        preview_path + "/destinations",
        headers=csrf(client),
        json={"expected_version": 0, "platform_names": [new["name"]]},
    )
    assert denied.status_code == 409, denied.text

    choices = (await client.get("/api/v1/content/media-plan/platforms")).json()
    assert {choice["name"] for choice in choices} == set(originals) | {new["name"]}
    for choice in choices:
        response = await client.get(
            "/api/v1/content/media-plan", params={"platform_id": choice["id"]}
        )
        assert response.status_code == 200, response.text
        assert response.json()["platform"] == choice
        plan = response.json()["days"]
        [first_entry] = plan[0]["entries"]
        assert first_entry["draft_id"] == (drafts[0] if choice["id"] == new["id"] else drafts[2])
        assert {target["platform"] for target in first_entry["destinations"]} == {choice["name"]}
        assert plan[0]["development"] == {"limit": 1, "used": 0, "forecast": 1}
        if choice["id"] == new["id"]:
            assert [entry["draft_id"] for entry in plan[1]["entries"]] == [drafts[1]]
    await asyncio.gather(
        *(_dispatch_due_publications(database_sessions, publisher, now) for _ in range(2))
    )
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert len(publisher.sent) == 30
    destinations = (await client.get(f"/api/v1/distribution/{drafts[0]}/schedule")).json()
    assert {target["platform_name"] for target in destinations["automatic_targets"]} == set(
        originals
    ) | {new["name"]}
    latest = (await client.get(f"/api/v1/content/{drafts[2]}")).json()["source_url"]
    first = (await client.get(f"/api/v1/content/{drafts[0]}")).json()["source_url"]
    assert first != latest
    assert {(req.destination_url.split("/")[2], req.source_url) for req in publisher.sent[18:]} == {
        ("first.test", latest),
        ("second.test", latest),
        ("third.test", latest),
        ("new.test", first),
    }
    disabled = await client.put(
        f"/api/v1/sources/internal/{source.id}/enabled",
        headers=csrf(client),
        json={"enabled": False},
    )
    assert disabled.status_code == 200, disabled.text
    now += timedelta(days=1)
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert len(publisher.sent) == 33
    assert all(req.destination_url.startswith("https://new.test/") for req in publisher.sent[-3:])
    assert all(req.source_url == publisher.sent[9].source_url for req in publisher.sent[-3:])
    async with database_sessions.begin() as session:
        request = next(
            item
            for item in publisher.sent[18:30]
            if item.destination_url.startswith("https://new.test/")
        )
        publication, _ = await materialize_publication(session, request.attempt_id)
        assert str(publication.platform_id) == new["id"]


async def test_news_approved_before_first_platform_gets_a_route(
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = (
        utc_now()
        .astimezone(ZoneInfo("Europe/Belgrade"))
        .replace(hour=14, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )
    for module in (automatic_worker, media_plan):
        monkeypatch.setattr(module, "utc_now", lambda: now)
    client, publisher = development_publication
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 0)
        batch = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(_event(source, _EFFECT, days_ago=120, name="early"),),
                advance_cursor=True,
                next_cursor="complete",
                initial_complete=True,
            ),
        )
    await run_batch(database_sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    draft_id = await _draft_news(client, batch.records[0].revision_id)
    await _approve_texts(client, database_sessions, draft_id)
    path = f"/api/v1/approvals/{draft_id}"
    preview = (await client.get(path)).json()
    assert preview["targets"] == []
    approval = await _confirm(client, draft_id, preview["preview_token"])
    unconfigured = await _register(
        client,
        {
            "name": "Аккаунт ещё не настроен",
            "adapter": "telegram",
            "destinations": [
                {"language": lang, "enabled": False} for lang in ("en", "ru", "sr-Latn")
            ],
        },
    )
    response = await client.get(
        "/api/v1/content/media-plan", params={"platform_id": unconfigured["id"]}
    )
    assert response.status_code == 200, response.text
    [waiting] = response.json()["unscheduled"]
    assert waiting["draft_id"] == draft_id and waiting["blocker"] == "automatic_route_unavailable"
    assert not any(day["entries"] for day in response.json()["days"])
    platform = await _register(client, _platform("Поздняя площадка", "later"))
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert publisher.sent == []
    await _qualify_fixture_routes(database_sessions, platform)
    state = (await client.get(path)).json()["approval"]
    assert state["current"] and state["id"] == approval["id"]
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert {req.language.value for req in publisher.sent} == {"ru", "en", "sr-Latn"}


async def test_shared_limit_and_mixed_slots_govern_delivery_on_each_platform(
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_publication_media_plan import _external, _schedule, _set_clock

    client, publisher = development_publication
    zone = ZoneInfo("Europe/Belgrade")
    now = utc_now().astimezone(zone).replace(hour=6, minute=0, second=0, microsecond=0)
    _set_clock(monkeypatch, lambda: now)
    editor = await editor_principal(client, database_sessions)
    main = await _register(client, _platform("Основная", "main"))
    other = await _register(client, _platform("Вторая", "other"))
    for platform in (main, other):
        await _qualify_fixture_routes(database_sessions, platform)
    quota = "/api/v1/distribution/development-quota"
    assert (await client.get(quota)).json() == {"daily_limit": 1}
    for value in (-1, True, 1.5):
        assert (
            await client.put(quota, headers=csrf(client), json={"daily_limit": value})
        ).status_code == 422
    response = await client.put(
        quota, headers=csrf(client), json={"daily_limit": 2, "expected_limit": 1}
    )
    assert response.status_code == 200 and response.json() == {"daily_limit": 2}
    assert (
        await client.put(quota, headers=csrf(client), json={"daily_limit": 0, "expected_limit": 1})
    ).status_code == 409
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 0)
        records = []
        for i in range(3):
            raw = _event(source, _EFFECT, days_ago=10 - i, name=f"mixed-{i}")
            records.append(raw.model_copy(update={"url": raw.url.split("#")[0] + f"#L{10 + i}"}))
        batch = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=tuple(records),
                next_cursor="complete",
                advance_cursor=True,
                initial_complete=True,
            ),
        )
    await run_batch(database_sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    internal = []
    for record in batch.records:
        path = await _schedule_news(client, database_sessions, record.revision_id, main["name"])
        internal.append(path.split("/")[-2])
    external = []
    for i in range(2):
        draft = await _external(
            client, database_sessions, f"mixed-{i}", now - timedelta(days=2 - i)
        )
        await _schedule(client, draft, main)
        external.append(draft)
    plan_path = "/api/v1/content/media-plan"

    async def today(platform_id: str) -> dict[str, Any]:
        response = await client.get(plan_path, params={"platform_id": platform_id})
        assert response.status_code == 200
        return cast(dict[str, Any], response.json()["days"][0])

    expected = [internal[0], external[0], internal[1], external[1]]
    initial = await today(main["id"])
    assert [row["draft_id"] for row in initial["entries"]] == expected
    instants = [datetime.fromisoformat(row["scheduled_at"]) for row in initial["entries"]]
    assert [t.astimezone(zone).strftime("%H:%M") for t in instants] == [
        "09:30",
        "12:30",
        "15:30",
        "18:30",
    ]
    assert [
        datetime.fromisoformat(row["scheduled_at"]).astimezone(zone).strftime("%H:%M")
        for row in (await today(other["id"]))["entries"]
    ] == ["11:00", "17:00"]
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert not publisher.sent
    for hour, minute, count in [
        (9, 29, 0),
        (9, 30, 3),
        (11, 0, 6),
        (12, 30, 9),
        (15, 30, 12),
        (17, 0, 15),
        (18, 30, 18),
    ]:
        now = now.replace(hour=hour, minute=minute)
        await _dispatch_due_publications(database_sessions, publisher, now)
        assert len(publisher.sent) == count, (
            now,
            [(r.source_url, r.destination_url) for r in publisher.sent],
        )
    assert (await today(main["id"]))["development"]["used"] == 2
    assert (await today(other["id"]))["development"]["used"] == 2
    response = await client.put(quota, headers=csrf(client), json={"daily_limit": 0})
    assert response.status_code == 200
    now += timedelta(days=1)
    assert (await today(other["id"]))["development"] == {"limit": 0, "used": 0, "forecast": 0}


async def test_development_channel_selection_controls_forecast_delivery_and_backfill(
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, publisher = development_publication
    now = (
        utc_now()
        .astimezone(ZoneInfo("Europe/Belgrade"))
        .replace(hour=14, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )
    for module in (automatic_worker, media_plan):
        monkeypatch.setattr(module, "utc_now", lambda: now)
    editor = await editor_principal(client, database_sessions)
    first = await _register(client, _platform("Первая", "first"))
    second = await _register(client, _platform("Вторая", "second"))
    for platform in (first, second):
        await _qualify_fixture_routes(database_sessions, platform)
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 0)
        records = []
        for i in range(2):
            event = _event(source, _EFFECT, days_ago=100 - i, name=f"event-{i}")
            records.append(
                event.model_copy(update={"url": event.url.split("#")[0] + f"#L{10 + i}"})
            )
        batch = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=tuple(records),
                advance_cursor=True,
                next_cursor="done",
                initial_complete=True,
            ),
        )
    await run_batch(database_sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    old, new = [
        (await _schedule_news(client, database_sessions, record.revision_id, first["name"])).split(
            "/"
        )[-2]
        for record in batch.records
    ]
    path = f"/api/v1/approvals/{old}"
    preview = (await client.get(path)).json()
    channels = preview["development_channels"]
    assert len(channels) == 6 and all(item["included"] for item in channels)

    async def select_channel(item: dict[str, Any], included: bool) -> int:
        return (
            await client.put(
                f"{path}/channels/{item['destination_id']}",
                headers=csrf(client),
                json={"included": included},
            )
        ).status_code

    async def plan_for(platform: dict[str, Any]) -> dict[str, Any]:
        response = await client.get(
            "/api/v1/content/media-plan", params={"platform_id": platform["id"]}
        )
        assert response.status_code == 200, response.text
        return cast(dict[str, Any], response.json())

    # Задачи уже созданы, но вызов адаптера пока не начался.
    async with database_sessions.begin() as session:
        await enqueue_due_automatic_deliveries(
            session, now, 30, adapter_keys={PUBLICATION_FIXTURE_KEY}
        )
    english = next(
        item for item in channels if item["platform_id"] == first["id"] and item["language"] == "en"
    )
    assert await select_channel(english, False) == 204
    assert await select_channel(english, False) == 204
    before = (await plan_for(second))["days"][0]["entries"]
    assert {t["language"] for t in before[0]["destinations"]} == {"ru", "en", "sr-Latn"}
    for item in channels:
        if item["platform_id"] == second["id"]:
            assert await select_channel(item, False) == 204
    first_remaining = [
        item for item in channels if item["platform_id"] == first["id"] and item != english
    ]

    async def queued_job_ids() -> set[UUID]:
        async with database_sessions() as session:
            return set(
                await session.scalars(
                    select(Job.id).where(
                        Job.kind == AUTOMATIC_DELIVERY_KIND, Job.state == JobState.QUEUED
                    )
                )
            )

    queued_before = await queued_job_ids()
    assert queued_before
    for item in first_remaining:
        assert await select_channel(item, False) == 204
    disabled = (await client.get(path)).json()
    assert disabled["targets"] == [] and disabled["blocker"] == "choose_destinations"
    assert disabled["approval"]["current"]
    for item in first_remaining:
        assert await select_channel(item, True) == 204
    assert await queued_job_ids() == queued_before
    first_plan = await plan_for(first)
    [entry] = first_plan["days"][0]["entries"]
    assert entry["draft_id"] == old
    assert {item["language"] for item in entry["destinations"]} == {"ru", "sr-Latn"}
    second_plan = await plan_for(second)
    assert [e["draft_id"] for e in second_plan["days"][0]["entries"]] == [new]
    assert old not in {e["draft_id"] for day in second_plan["days"] for e in day["entries"]}
    assert old not in {e["draft_id"] for e in second_plan["unscheduled"]}
    await _dispatch_due_publications(database_sessions, publisher, now)
    old_url = (await client.get(f"/api/v1/content/{old}")).json()["source_url"]
    new_url = (await client.get(f"/api/v1/content/{new}")).json()["source_url"]
    assert old_url != new_url and len(publisher.sent) == 5
    assert {req.destination_url for req in publisher.sent if req.source_url == old_url} == {
        "https://first.test/ru",
        "https://first.test/sr-Latn",
    }
    assert {req.destination_url for req in publisher.sent if req.source_url == new_url} == {
        "https://second.test/ru",
        "https://second.test/en",
        "https://second.test/sr-Latn",
    }
    russian = next(
        item for item in channels if item["platform_id"] == first["id"] and item["language"] == "ru"
    )
    assert await select_channel(russian, False) == 409
    queued_before = await queued_job_ids()
    assert await select_channel(english, True) == 204
    [english_job] = await queued_job_ids() - queued_before
    assert await select_channel(english, False) == 204
    handler = build_automatic_delivery_handler(
        {PUBLICATION_FIXTURE_KEY: publisher}, admit=admit_automatic_delivery
    )

    async def reinclude_before_finish(sessions: Sessions, lease: Lease) -> Handler:
        finish = await handler.prepare(sessions, lease)
        assert await select_channel(english, True) == 204
        return finish

    await run_batch(
        database_sessions,
        {AUTOMATIC_DELIVERY_KIND: PreparedHandler(reinclude_before_finish)},
        job_ids=[english_job],
        max_jobs=1,
        clock=lambda: now,
    )
    assert await queued_job_ids() == queued_before | {english_job}
    now += timedelta(minutes=2)
    later = await _register(client, _platform("Новая", "later"))
    await _qualify_fixture_routes(database_sessions, later)
    await _dispatch_due_publications(database_sessions, publisher, now)
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert [req.destination_url for req in publisher.sent if req.source_url == old_url].count(
        "https://first.test/en"
    ) == 1
    assert {
        req.destination_url
        for req in publisher.sent
        if req.source_url == old_url and "later.test" in req.destination_url
    } == {
        "https://later.test/ru",
        "https://later.test/en",
        "https://later.test/sr-Latn",
    }
