import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from functools import partial
from uuid import UUID

import pytest
from conftest import editor_principal
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from test_development_news import _EFFECT, _IMPACT, _TECHNICAL, _event, _Provider, _source
from test_publication_targets import (
    PUBLICATION_FIXTURE_KEY,
    PublicationFixturePublisher,
    Sessions,
    _approve_texts,
    _choose,
    _confirm,
    _platform,
    _qualify_fixture_routes,
    _register,
)
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.development_news import (
    DEVELOPMENT_NEWS_KIND,
    DevelopmentProposal,
    build_development_news_handler,
)
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import automatic_worker, development_queue, media_plan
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
from aelev_media_engine.worker import run_batch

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


async def _schedule_news(
    client: AsyncClient, sessions: Sessions, revision_id: UUID, platform_name: str
) -> str:
    draft_id = await _draft_news(client, revision_id)
    await _approve_texts(client, sessions, draft_id)
    selected = await _choose(client, draft_id, 0, [platform_name])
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
    edited = await client.patch(
        f"{content}/{external}",
        headers=csrf(client),
        json={"version": current.json()["version"], "language": "ru", "text": "Новый комментарий."},
    )
    assert edited.status_code == 200, edited.text
    assert await listing("external", False) == [external]
    assert await listing("external", True) == []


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
    response = await client.get("/api/v1/content/media-plan")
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
    started_at = utc_now().replace(hour=12, minute=0, second=0, microsecond=0)
    now = started_at
    for module in (automatic_worker, development_queue, media_plan):
        monkeypatch.setattr(module, "utc_now", lambda: now)
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert len(publisher.sent) == 3
    assert all(
        item["attempt_state"] == "accepted" for item in (await client.get(first_routes)).json()
    )
    waiting = (await client.get(older_routes)).json()
    assert len(waiting) == 3
    assert all(item["job_state"] == "queued" and item["attempt_id"] is None for item in waiting)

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

        restored = await restarted.get("/api/v1/content/media-plan")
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
            "/api/v1/content/media-plan", params={"start_date": first_day["date"]}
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
    now = utc_now().replace(hour=12, minute=0, second=0, microsecond=0)
    for module in (automatic_worker, development_queue, media_plan):
        monkeypatch.setattr(module, "utc_now", lambda: now)
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert not publisher.sent
    assert all(item["attempt_id"] is None for item in (await client.get(first)).json())
    incomplete_queue = (await client.get(queue_url)).json()
    assert incomplete_queue["history_ready"]
    assert incomplete_queue["blocked_by"]["source_revision_id"] == str(revisions[0])
    plan_url = "/api/v1/content/media-plan"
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
    assert [proposal["status"] for proposal in proposals] == ["technical_only"]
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
    assert all(request.editorial_tag == "AELEV-development" for request in publisher.sent)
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
