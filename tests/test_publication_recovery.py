import asyncio
from datetime import datetime, timedelta
from functools import partial

import pytest
from conftest import editor_principal
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_development_release import _dispatch_due_publications
from test_editorial_api import _editorial_token
from test_publication_media_plan import _set_clock
from test_publication_targets import (
    PUBLICATION_FIXTURE_KEY,
    PublicationFixturePublisher,
    Sessions,
    _approve_texts,
    _choose,
    _confirm,
    _external_draft_for_publication,
    _new_draft,
    _platform,
    _qualify_fixture_routes,
    _register,
)
from test_publication_targets import publication_client as publication_client
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.job_models import Job, JobAttempt, JobState
from aelev_media_engine.jobs import Failure, utc_now
from aelev_media_engine.publication import automatic_worker
from aelev_media_engine.publication.automatic_admission import admit_automatic_delivery
from aelev_media_engine.publication.automatic_models import AutomaticDeliveryAttempt
from aelev_media_engine.publication.automatic_schedule import enqueue_due_automatic_deliveries
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.automatic_worker import (
    AUTOMATIC_DELIVERY_KIND,
    build_automatic_delivery_handler,
)
from aelev_media_engine.publication.control_transport import ControlObservation
from aelev_media_engine.sources import editorial
from aelev_media_engine.sources.service import revoke_source_access
from aelev_media_engine.worker import run_batch

pytestmark = pytest.mark.postgres


async def _prepare(client: AsyncClient, sessions: Sessions) -> str:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, _platform("Площадка редакции", "editorial"))
    await _qualify_fixture_routes(sessions, platform)
    return str(platform["name"])


@pytest.mark.parametrize(("group", "sent_before"), [("own", 0), ("own", 1), ("external", 0)])
async def test_replace_revoked_approval_preserves_started_deliveries(
    publication_client: AsyncClient, database_sessions: Sessions, sent_before: int, group: str
) -> None:
    client = publication_client
    name = await _prepare(client, database_sessions)
    if group == "external":
        draft, *_ = await _external_draft_for_publication(
            client,
            database_sessions,
            await editor_principal(client, database_sessions),
            telegram=False,
        )
    else:
        draft = await _new_draft(client, "Согласованный текст.")

    async def listed(approved: bool) -> bool:
        response = await client.get(
            "/api/v1/content", params={"source_group": group, "release_approved": approved}
        )
        assert response.status_code == 200
        return draft in {item["id"] for item in response.json()}

    await _approve_texts(client, database_sessions, draft)
    preview = await _choose(client, draft, 0, [name])
    editor = await _editorial_token(client, "writer", "editor")
    url = f"/api/v1/approvals/{draft}"
    response = await client.post(
        url, headers=editor, json={"expected_preview_token": preview["preview_token"]}
    )
    assert response.status_code == 200, response.text
    old = response.json()
    assert await listed(True) and not await listed(False)
    publisher = PublicationFixturePublisher()
    if sent_before:
        await _dispatch_due_publications(database_sessions, publisher, utc_now(), max_jobs=1)
    actor = f"/api/v1/auth/actors/{old['editor_id']}"
    change = {"roles": ["operator"]} if group == "external" else {"enabled": False}
    revoked = await client.patch(actor, headers=csrf(client), json=change)
    assert revoked.is_success
    await _dispatch_due_publications(database_sessions, publisher, utc_now())
    assert len(publisher.sent) == sent_before
    current = (await client.get(url)).json()
    assert not current["approval"]["current"]
    assert await listed(False) and not await listed(True)
    renewed = await _confirm(client, draft, current["preview_token"])
    assert renewed["id"] != old["id"] and renewed["editor_id"] != old["editor_id"]
    assert await listed(True) and not await listed(False)
    assert await _confirm(client, draft, current["preview_token"]) == renewed
    if group == "external":
        return  # Время выпуска внешнего материала определяет медиаплан.
    await _dispatch_due_publications(database_sessions, publisher, utc_now())
    assert len(publisher.sent) == len({item.destination_id for item in publisher.sent}) == 3


@pytest.mark.parametrize("slow_lookup", [False, True])
async def test_slow_scheduler_allows_lookup_but_not_a_new_send(
    publication_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    slow_lookup: bool,
) -> None:
    client = publication_client
    name = await _prepare(client, database_sessions)
    draft = await _new_draft(client, "Согласованный текст.")
    await _approve_texts(client, database_sessions, draft)
    preview = await _choose(client, draft, 0, [name])
    await _confirm(client, draft, preview["preview_token"])

    class Publisher(PublicationFixturePublisher):
        async def lookup(
            self, request: AutomaticDeliveryRequest, provider_reference: str | None
        ) -> ControlObservation:
            if slow_lookup:
                await asyncio.sleep(30)
            return await super().lookup(request, provider_reference)

    publisher = Publisher()
    await _dispatch_due_publications(database_sessions, publisher, utc_now(), max_jobs=1)
    assert len(publisher.sent) == 1
    now = utc_now() + timedelta(minutes=2)
    monkeypatch.setattr(automatic_worker, "utc_now", lambda: now)

    async def slow_schedule(session: AsyncSession, now: datetime, limit: int) -> None:
        await enqueue_due_automatic_deliveries(
            session, now, limit, adapter_keys={PUBLICATION_FIXTURE_KEY}
        )
        await asyncio.sleep(0.85)

    handler = build_automatic_delivery_handler(
        {PUBLICATION_FIXTURE_KEY: publisher}, admit=admit_automatic_delivery
    )
    result = await run_batch(
        database_sessions,
        {AUTOMATIC_DELIVERY_KIND: handler},
        clock=lambda: now,
        max_seconds=3,
        schedule_due=slow_schedule,
    )
    assert result.claimed == 1 and not result.timed_out
    assert len(publisher.sent) == 1
    async with database_sessions() as session:
        jobs = list(await session.scalars(select(Job).where(Job.kind == AUTOMATIC_DELIVERY_KIND)))
        assert sum(job.state == JobState.QUEUED and job.attempts == 0 for job in jobs) == 2
        [attempt] = await session.scalars(select(AutomaticDeliveryAttempt))
        [started] = [job for job in jobs if job.attempts]
        if slow_lookup:
            assert attempt.state == "accepted" and started.state == JobState.QUEUED
            last = await session.get(JobAttempt, (started.id, started.attempts))
            assert last is not None and last.error_code == Failure.DEFERRED
        else:
            assert attempt.state == "published" and started.state == JobState.SUCCEEDED


async def test_short_remaining_batch_time_keeps_unsent_languages_queued(
    publication_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = publication_client
    name = await _prepare(client, database_sessions)
    draft = await _new_draft(client, "Согласованный текст.")
    await _approve_texts(client, database_sessions, draft)
    preview = await _choose(client, draft, 0, [name])
    await _confirm(client, draft, preview["preview_token"])

    class SlowPublisher(PublicationFixturePublisher):
        async def publish(self, request: AutomaticDeliveryRequest) -> ControlObservation:
            await asyncio.sleep(1.1)
            return await super().publish(request)

    publisher = SlowPublisher()
    handler = build_automatic_delivery_handler(
        {PUBLICATION_FIXTURE_KEY: publisher}, admit=admit_automatic_delivery
    )
    result = await run_batch(
        database_sessions,
        {AUTOMATIC_DELIVERY_KIND: handler},
        max_seconds=3,
        schedule_due=partial(
            enqueue_due_automatic_deliveries, adapter_keys={PUBLICATION_FIXTURE_KEY}
        ),
    )
    assert result.claimed == 1 and not result.timed_out
    async with database_sessions() as session:
        states = await session.scalars(select(Job.state).where(Job.kind == AUTOMATIC_DELIVERY_KIND))
        assert list(states) == [JobState.QUEUED] * 3
        assert list(await session.scalars(select(AutomaticDeliveryAttempt.state))) == ["accepted"]
    fast = PublicationFixturePublisher()
    await _dispatch_due_publications(database_sessions, fast, utc_now())
    sent = publisher.sent + fast.sent
    assert len(sent) == len({item.destination_id for item in sent}) == 3


@pytest.mark.parametrize("revoke", [False, True])
@pytest.mark.parametrize("telegram", [False, True], ids=["rss", "telegram"])
async def test_requeue_imported_post_still_checks_source_access(
    publication_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    telegram: bool,
    revoke: bool,
) -> None:
    client = publication_client
    name = await _prepare(client, database_sessions)
    editor = await editor_principal(client, database_sessions)
    draft, source_id, _, _ = await _external_draft_for_publication(
        client, database_sessions, editor, telegram=telegram
    )
    await _approve_texts(client, database_sessions, draft)
    preview = await _choose(client, draft, 0, [name])
    await _confirm(client, draft, preview["preview_token"])
    future = (utc_now() + timedelta(days=15)).replace(hour=8, minute=0, second=0, microsecond=0)
    _set_clock(monkeypatch, lambda: future)
    monkeypatch.setattr(editorial, "utc_now", lambda: future)
    [item] = (await client.get("/api/v1/content/expired")).json()
    response = await client.post(
        f"/api/v1/content/{draft}/requeue",
        headers=csrf(client),
        json={"approval_id": item["approval_id"]},
    )
    assert response.status_code == 204, response.text
    path = f"/api/v1/approvals/{draft}"
    assert (await client.get(path)).json()["approval"]["current"]
    if revoke:
        async with database_sessions.begin() as session:
            await revoke_source_access(session, source_id, principal=editor)
        assert (await client.get(path)).json()["blocker"] == "source_unavailable"
    future = future.replace(hour=13)
    publisher = PublicationFixturePublisher()
    await _dispatch_due_publications(database_sessions, publisher, future)
    assert len(publisher.sent) == (0 if revoke else 3)
