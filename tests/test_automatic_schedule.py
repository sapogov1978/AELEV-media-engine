from datetime import datetime, timedelta
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from test_development_release import _dispatch_due_publications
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
from test_publication_targets import publication_client as publication_client
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.automatic_models import (
    AutomaticDeliveryAttempt,
    AutomaticDeliveryIntent,
)
from aelev_media_engine.publication.automatic_schedule import enqueue_due_automatic_deliveries
from aelev_media_engine.publication.automatic_worker import AUTOMATIC_DELIVERY_KIND
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.models import Platform, PublicationApproval

pytestmark = pytest.mark.postgres


async def _queue_due(database_sessions: Sessions, now: datetime) -> None:
    async with database_sessions.begin() as session:
        await enqueue_due_automatic_deliveries(
            session, now, 20, adapter_keys=frozenset({PUBLICATION_FIXTURE_KEY})
        )


async def test_scheduler_queues_only_current_qualified_targets(
    publication_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, _platform("Площадка редакции", "editorial"))
    old_routes = await _qualify_fixture_routes(database_sessions, platform)
    draft_id = await _new_draft(client, "Материал с несколькими назначениями.")
    await _approve_texts(client, database_sessions, draft_id)
    preview = await _choose(client, draft_id, 0, [platform["name"]])
    approval = await _confirm(client, draft_id, preview["preview_token"])
    approval_id = UUID(approval["id"])
    targets = {target["language"]: target for target in approval["targets"]}
    assert set(targets) == {"en", "ru", "sr-Latn"}

    now = utc_now()
    scheduled = await client.put(
        f"/api/v1/distribution/{draft_id}/schedule",
        headers=csrf(client),
        json={
            "approval_id": str(approval_id),
            "scheduled_at": (now - timedelta(seconds=1)).isoformat(),
        },
    )
    assert scheduled.status_code == 200, scheduled.text

    english_target = targets["en"]["destination_id"]
    async with database_sessions.begin() as session:
        newer_route = await propose_control_route(
            session,
            UUID(english_target),
            adapter_key=PUBLICATION_FIXTURE_KEY,
            credential_ref=f"fixture:new:{english_target}",
            now=now,
        )
        assert newer_route.id != old_routes[english_target]
        assert newer_route.qualified_at is None
        stored = await session.get_one(PublicationApproval, approval_id)
        stored.targets = [
            {**target, "revision_id": None} if target["language"] == "sr-Latn" else target
            for target in stored.targets
        ]

    await _queue_due(database_sessions, now)
    await _queue_due(database_sessions, now)

    async with database_sessions() as session:
        intents = await session.scalars(
            select(AutomaticDeliveryIntent).where(
                AutomaticDeliveryIntent.approval_id == approval_id
            )
        )
        [intent] = intents.all()
        assert intent.destination_id == UUID(targets["ru"]["destination_id"])
        assert intent.route_id == old_routes[str(intent.destination_id)]
        jobs = await session.scalars(select(Job).where(Job.kind == AUTOMATIC_DELIVERY_KIND))
        assert [job.payload for job in jobs] == [{"intent_id": str(intent.id)}]


async def test_scheduler_uses_route_qualified_after_approval_without_rewriting_snapshot(
    publication_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, _platform("Площадка редакции", "editorial"))
    draft_id = await _new_draft(client, "Публикация с подготовкой маршрута.")
    await _approve_texts(client, database_sessions, draft_id)
    preview = await _choose(client, draft_id, 0, [platform["name"]])
    approval = await _confirm(client, draft_id, preview["preview_token"])
    approval_id = UUID(approval["id"])
    assert len(approval["targets"]) == 3
    assert all(target.get("route_id") is None for target in approval["targets"])
    scheduled = await client.get(f"/api/v1/distribution/{draft_id}/schedule")
    assert scheduled.status_code == 200, scheduled.text
    assert scheduled.json()["approval_id"] == str(approval_id)

    now = utc_now()
    await _queue_due(database_sessions, now)
    async with database_sessions.begin() as session:
        assert (
            await session.scalar(
                select(AutomaticDeliveryIntent.id).where(
                    AutomaticDeliveryIntent.approval_id == approval_id
                )
            )
            is None
        )
        destination = next(item for item in platform["destinations"] if item["language"] == "en")
        saved_platform = await session.get_one(Platform, UUID(platform["id"]))
        saved_platform.version += 1
        await session.flush()
        route = await propose_control_route(
            session,
            UUID(destination["id"]),
            adapter_key=PUBLICATION_FIXTURE_KEY,
            credential_ref=f"fixture:{destination['id']}",
            now=now,
        )
        await session.flush()
        (await session.get_one(ControlRoute, route.id)).qualified_at = now

    updated = (await client.get(f"/api/v1/approvals/{draft_id}")).json()
    assert updated["approval"]["current"]
    assert updated["approval"]["id"] == str(approval_id)

    await _queue_due(database_sessions, now)
    await _queue_due(database_sessions, now)
    async with database_sessions() as session:
        intents = await session.scalars(
            select(AutomaticDeliveryIntent).where(
                AutomaticDeliveryIntent.approval_id == approval_id
            )
        )
        [intent] = intents.all()
        assert intent.destination_id == UUID(destination["id"])
        assert intent.route_id == route.id
        stored = await session.get_one(PublicationApproval, approval_id)
        assert stored.targets == approval["targets"]
        jobs = await session.scalars(select(Job).where(Job.kind == AUTOMATIC_DELIVERY_KIND))
        assert [job.payload for job in jobs] == [{"intent_id": str(intent.id)}]

    publisher = PublicationFixturePublisher()
    await _dispatch_due_publications(database_sessions, publisher, now)
    [sent] = publisher.sent
    assert sent.language.value == "en" and str(sent.destination_id) == destination["id"]
    assert sent.destination_url == destination["url"] and sent.route_id == route.id


@pytest.mark.parametrize(
    ("pinned", "prior_state"),
    [(False, "dead_letter"), (False, "queued"), (True, "dead_letter"), (False, "started")],
    ids=["failed", "queued", "explicit", "started"],
)
async def test_scheduler_rebinds_only_unpinned_unstarted_intents(
    publication_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    pinned: bool,
    prior_state: str,
) -> None:
    client = publication_client
    started = prior_state == "started"
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    data = _platform("Площадка редакции", "editorial")
    for destination in data["destinations"]:
        if destination["language"] != "en":
            destination["enabled"] = False
    platform = await _register(client, data)
    original_routes = await _qualify_fixture_routes(database_sessions, platform)
    [(destination_id, original_route_id)] = original_routes.items()
    draft_id = await _new_draft(client, "Выпуск до первой отправки.")
    await _approve_texts(client, database_sessions, draft_id)
    selection = await client.put(
        f"/api/v1/approvals/{draft_id}/destinations",
        headers=csrf(client),
        json={
            "expected_version": 0,
            "platform_names": [platform["name"]],
            "automatic_routes": {destination_id: str(original_route_id)} if pinned else {},
        },
    )
    assert selection.status_code == 200, selection.text
    approval = await _confirm(client, draft_id, selection.json()["preview_token"])
    approval_id = UUID(approval["id"])
    now = utc_now()
    await _queue_due(database_sessions, now)
    publisher = PublicationFixturePublisher()
    if started:
        await _dispatch_due_publications(database_sessions, publisher, now)
        assert len(publisher.sent) == 1
    async with database_sessions.begin() as session:
        intents = await session.scalars(
            select(AutomaticDeliveryIntent).where(
                AutomaticDeliveryIntent.approval_id == approval_id
            )
        )
        intent_id = intents.one().id
        original_jobs = await session.scalars(
            select(Job).where(Job.kind == AUTOMATIC_DELIVERY_KIND)
        )
        root_job = original_jobs.one()
        assert root_job.idempotency_key == str(intent_id)
        original_job_id = root_job.id
        if started:
            root_job.available_at = now
        elif prior_state == "dead_letter":
            root_job.state = JobState.DEAD_LETTER
        route = await propose_control_route(
            session,
            UUID(destination_id),
            adapter_key=PUBLICATION_FIXTURE_KEY,
            credential_ref=f"fixture:new:{destination_id}",
            now=now,
        )
        await session.flush()
        (await session.get_one(ControlRoute, route.id)).qualified_at = now

    await _queue_due(database_sessions, now)
    await _queue_due(database_sessions, now)
    if started:
        await _dispatch_due_publications(database_sessions, publisher, now)
        assert len(publisher.sent) == 1
    async with database_sessions() as session:
        intents = await session.scalars(
            select(AutomaticDeliveryIntent).where(
                AutomaticDeliveryIntent.approval_id == approval_id
            )
        )
        intent = intents.one()
        assert intent.id == intent_id
        assert intent.route_id == (original_route_id if pinned or started else route.id)
        if started:
            [attempt] = (await session.scalars(select(AutomaticDeliveryAttempt))).all()
            assert attempt.intent_id == intent_id and attempt.state == "published"
        jobs = (await session.scalars(select(Job).where(Job.kind == AUTOMATIC_DELIVERY_KIND))).all()
        keys = {job.idempotency_key for job in jobs}
        expected_keys = {str(intent_id)}
        if not pinned and prior_state == "dead_letter":
            expected_keys.add(f"{intent_id}:route:{route.id}")
        assert keys == expected_keys
        if prior_state == "queued":
            [job] = jobs
            assert job.id == original_job_id and job.state == JobState.QUEUED
        stored = await session.get_one(PublicationApproval, approval_id)
        assert stored.targets == approval["targets"]

    if prior_state == "queued":
        monkeypatch.setattr(
            publisher,
            "permits_target",
            lambda request: request.credential_ref == f"fixture:new:{destination_id}",
        )
        await _dispatch_due_publications(database_sessions, publisher, now)
        [sent] = publisher.sent
        assert sent.route_id == route.id
