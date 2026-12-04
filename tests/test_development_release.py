import asyncio
from datetime import timedelta
from uuid import UUID

import pytest
from conftest import editor_principal
from httpx import AsyncClient
from sqlalchemy import select
from test_development_news import _EFFECT, _IMPACT, _TECHNICAL, _event, _Provider, _source, _tick
from test_development_news import editorial as editorial
from test_publication_targets import (
    Sessions,
    _approve_texts,
    _choose,
    _confirm,
    _platform,
    _register,
)
from test_security_api import csrf

from aelev_media_engine.editorial.development_news import DevelopmentProposal
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import development_queue
from aelev_media_engine.publication.models import DevelopmentRelease
from aelev_media_engine.sources.schemas import SourceImportBatch
from aelev_media_engine.sources.service import active_development_sources, import_source_batch

pytestmark = pytest.mark.postgres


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
) -> dict[str, str]:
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
    return {
        target["language"]: f"{base}/destinations/{target['destination_id']}/manual"
        for target in selected["targets"]
    }


async def test_news_release_requires_all_sources_and_reserves_one_material_per_day(
    editorial: tuple[AsyncClient, _Provider],
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, provider = editorial
    queue_url = "/api/v1/content/development"
    editor = await editor_principal(client, database_sessions)
    platform = await _register(client, _platform("Редакционная площадка", "editorial"))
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
                    initial_complete=True,
                ),
            )
            revisions.append(imported.records[0].revision_id)

    await _tick(client)
    async with database_sessions.begin() as session:
        fifth = await _source(session, editor, 4)
    first = await _schedule_news(client, database_sessions, revisions[2], platform["name"])
    second = await _schedule_news(client, database_sessions, revisions[3], platform["name"])
    incomplete = await client.post(first["en"], headers=csrf(client))
    assert incomplete.status_code == 409
    assert "пяти репозиториев" in incomplete.json()["detail"]
    incomplete_queue = (await client.get(queue_url)).json()
    assert not incomplete_queue["history_ready"] and incomplete_queue["blocked_by"] is None
    plan_url = "/api/v1/content/media-plan"
    async with database_sessions.begin() as reader:
        await active_development_sources(reader)
        async with asyncio.timeout(5):
            response = await client.get(plan_url)
    assert response.status_code == 200, response.text
    incomplete_plan = response.json()
    assert {item["blocker"] for item in incomplete_plan["unscheduled"]} == {
        "development_import_pending"
    }

    async with database_sessions.begin() as session:
        await import_source_batch(
            session,
            SourceImportBatch(
                source_id=fifth.id,
                records=(),
                next_cursor="initial",
                advance_cursor=True,
                initial_complete=True,
            ),
        )

    unclassified = await client.post(first["en"], headers=csrf(client))
    assert unclassified.status_code == 409
    assert "более ранней новости" in unclassified.json()["detail"]
    before_screening = (await client.get(queue_url)).json()
    assert before_screening["history_ready"]
    assert before_screening["blocked_by"]["source_revision_id"] == str(revisions[0])
    assert before_screening["blocked_by"]["state"] == "preparation_pending"
    blocked_plan = (await client.get(plan_url)).json()
    assert {item["blocker"] for item in blocked_plan["unscheduled"]} == {"development_head_pending"}
    await _tick(client)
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
    failed = await client.post(first["en"], headers=csrf(client))
    assert failed.status_code == 409
    assert f"{revisions[1]} через /api/v1/content/from-source" in failed.json()["detail"]
    failure = (await client.get(queue_url, params={"limit": 1, "offset": 1})).json()
    assert [failure["blocked_by"]] == failure["items"]
    assert failure["blocked_by"]["state"] == "preparation_failed"
    assert failure["blocked_by"]["title"] is None

    older_draft_id = await _draft_news(client, revisions[1])

    waiting = (await client.get(queue_url, params={"limit": 1})).json()
    assert waiting["items"][0]["draft_id"] is None
    assert waiting["blocked_by"]["draft_id"] == older_draft_id
    assert waiting["blocked_by"]["title"] == "Очередь выдерживает перезапуск"

    needs_review = await client.post(first["en"], headers=csrf(client))
    assert needs_review.status_code == 409
    assert "более ранней новости" in needs_review.json()["detail"]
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

    started_at = utc_now()
    monkeypatch.setattr(development_queue, "utc_now", lambda: started_at)
    earlier, later = await asyncio.gather(
        client.post(first["en"], headers=csrf(client)),
        client.post(second["en"], headers=csrf(client)),
    )
    assert earlier.status_code == 200, earlier.text
    assert earlier.json()["editorial_tag"] == "AELEV-development"
    assert later.status_code == 409, later.text
    same_material = await client.post(first["ru"], headers=csrf(client))
    assert same_material.status_code == 200, same_material.text
    daily_limit = await client.post(second["en"], headers=csrf(client))
    assert daily_limit.status_code == 409
    assert "Сегодня уже начат" in daily_limit.json()["detail"]
    release_queue = (await client.get(queue_url)).json()
    assert release_queue["items"][2]["state"] == "release_started"
    assert release_queue["items"][2]["title"] == "Очередь выдерживает перезапуск"
    assert release_queue["blocked_by"]["source_revision_id"] == str(revisions[3])
    first_day, second_day, *_ = (await client.get(plan_url)).json()["days"]
    assert first_day["development"] == {"limit": 1, "used": 1, "forecast": 0}
    assert first_day["entries"][0]["timing"] == "started"
    assert second_day["entries"][0]["timing"] == "forecast"

    monkeypatch.setattr(development_queue, "utc_now", lambda: started_at + timedelta(days=1))
    assert (await client.post(first["sr-Latn"], headers=csrf(client))).status_code == 200
    assert (await client.post(second["en"], headers=csrf(client))).status_code == 200
    async with database_sessions() as session:
        recorded = await session.scalars(select(DevelopmentRelease.source_revision_id))
        assert set(recorded) == {revisions[2], revisions[3]}
