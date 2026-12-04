import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import timedelta
from time import time
from uuid import UUID, uuid4

import pytest
from conftest import editor_principal, run_cli
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_security_integration import TICK_SECRET, tick_headers
from test_source_provider_flow import SOURCE_API, _editor, _enable, _source_revisions
from test_source_provider_flow import source_client as source_client

from aelev_media_engine import source_sync
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import Failure, Lease, claim_next, fail, succeed, utc_now
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalResponse
from aelev_media_engine.source_adapters.contracts import SourceBatch, SourceRateLimited
from aelev_media_engine.source_adapters.runtime import SourceSnapshot
from aelev_media_engine.source_polling import enqueue_due_polls
from aelev_media_engine.source_sync import (
    SOURCE_REFRESH_KIND,
    prepare_source_refresh,
)
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.schemas import SourceAccess, SourceDraft, SourceKind, SourceUpdate
from aelev_media_engine.sources.service import (
    get_source,
    register_source,
    set_source_enabled,
    update_source,
)
from aelev_media_engine.worker import PreparedHandler, run_batch


async def _register(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    *,
    adapter: str,
    name: str,
    poll_seconds: int | None = None,
) -> UUID:
    principal = await editor_principal(client, sessions)
    async with sessions.begin() as session:
        draft = SourceDraft(
            adapter=adapter,
            external_id=name,
            display_name=name,
            url=f"https://sources.example.test/{name}",
            poll_interval_seconds=poll_seconds,
        )
        source = await register_source(session, draft, principal=principal)
        await update_source(session, source.id, SourceUpdate(access=SourceAccess.PUBLIC), principal)
        return source.id


@pytest.mark.postgres
async def test_signed_ticks_schedule_due_sources_and_resume_after_restart(
    source_client: AsyncClient,
    migrated_schema: Settings,
    monkeypatch: pytest.MonkeyPatch,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    headers = await _editor(source_client)
    feed_id = await _register(
        source_client, database_sessions, adapter="rss", name="feed", poll_seconds=120
    )
    page_id = await _register(source_client, database_sessions, adapter="web", name="page")
    pending_id = await _register(source_client, database_sessions, adapter="rss", name="pending")
    paused_id = await _register(source_client, database_sessions, adapter="web", name="paused")
    for source_id in (feed_id, page_id, paused_id):
        await _enable(source_client, str(source_id), headers)
    paused = await source_client.put(
        f"{SOURCE_API}/{paused_id}/enabled", headers=headers, json={"enabled": False}
    )
    assert paused.status_code == 200

    observed: list[tuple[UUID, str | None]] = []
    real_read = source_sync._read_public_source

    async def observe(
        snapshot: SourceSnapshot, *, sessions: async_sessionmaker[AsyncSession]
    ) -> SourceBatch:
        observed.append((snapshot.id, snapshot.cursor))
        return await real_read(snapshot, sessions=sessions)

    entries = b"<item><guid>first</guid><link>https://sources.example.test/news</link></item>"

    async def transport(scope: CredentialScope, endpoint: str, **_: object) -> ExternalResponse:
        if scope.provider == "rss":
            assert endpoint.endswith("/feed")
            body = b"<rss><channel>" + entries + b"</channel></rss>"
            content_type = "application/rss+xml"
        else:
            assert scope.provider == "web" and endpoint.endswith("/page")
            body = b"<html><head><title>Editorial page</title></head></html>"
            content_type = "text/html"
        return ExternalResponse(
            status_code=200,
            headers={"content-type": content_type},
            body=body,
            url=endpoint,
            content_type=content_type,
        )

    monkeypatch.setattr(source_sync, "_read_public_source", observe)
    monkeypatch.setattr(source_sync, "request_external", transport)
    first_results = await asyncio.gather(
        *(
            source_client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
            for _ in range(2)
        )
    )
    assert all(reply.status_code == 200 and reply.json()["failed"] == 0 for reply in first_results)
    assert sum(reply.json()["succeeded"] for reply in first_results) == 4
    assert sorted(observed) == sorted([(feed_id, None), (page_id, None)])
    async with database_sessions() as session:
        first = (await get_source(session, feed_id)).cursor
        assert first
        for source_id in (pending_id, paused_id):
            assert (await get_source(session, source_id)).cursor is None

    engine = create_engine(migrated_schema)
    try:
        async with create_sessions(engine).begin() as session:
            for source_id in (feed_id, page_id):
                source = await session.get(Source, source_id)
                assert source is not None and source.poll_job_id is not None
                job = await session.get(Job, source.poll_job_id)
                assert job is not None
                job.created_at = utc_now() - timedelta(minutes=5)
                source.last_read_at = job.created_at
    finally:
        await engine.dispose()

    entries += b"<item><guid>second</guid><link>https://sources.example.test/another</link></item>"
    restarted = create_app(
        migrated_schema, inbound_settings=InboundSettings(tick_secret=SecretStr(TICK_SECRET))
    )
    async with (
        restarted.router.lifespan_context(restarted),
        AsyncClient(
            transport=ASGITransport(app=restarted), base_url="https://editor.test"
        ) as worker,
    ):
        second = await worker.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
        assert second.status_code == 200 and second.json()["succeeded"] == 2
        early = await worker.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
        assert early.status_code == 200 and early.json()["claimed"] == 0

    assert observed[-1] == (feed_id, first)
    assert len(observed) == 3
    async with database_sessions() as session:
        assert (await get_source(session, feed_id)).cursor != first
    revisions = await _source_revisions(database_sessions, str(feed_id))
    assert {item.external_id for item in revisions} == {"first", "second"}


@pytest.mark.postgres
async def test_poll_resumes_lost_lease_and_waits_for_provider_after_terminal_error(
    source_client: AsyncClient,
    migrated_schema: Settings,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    headers = await _editor(source_client)
    source_id = await _register(
        source_client, database_sessions, adapter="rss", name="feed", poll_seconds=60
    )
    await _enable(source_client, str(source_id), headers)
    engine = create_engine(migrated_schema)
    sessions = create_sessions(engine)
    start = utc_now()
    kind = (SOURCE_REFRESH_KIND,)
    try:
        async with sessions.begin() as session:
            await enqueue_due_polls(session, start, 1)
            first = await claim_next(session, now=start, lease_for=timedelta(minutes=1), kinds=kind)
            assert isinstance(first, Lease)
        recovery = start + timedelta(minutes=2)
        async with sessions.begin() as session:
            await enqueue_due_polls(session, recovery, 1)
            second = await claim_next(
                session, now=recovery, lease_for=timedelta(minutes=1), kinds=kind
            )
            assert isinstance(second, Lease)
            assert second.job_id == first.job_id and second.token != first.token
            assert (await session.scalars(select(Job.id))).all() == [first.job_id]
        final_attempt = start + timedelta(minutes=4)
        retry_at = start + timedelta(hours=2)
        async with sessions.begin() as session:
            third = await claim_next(
                session, now=final_attempt, lease_for=timedelta(minutes=1), kinds=kind
            )
            assert isinstance(third, Lease) and third.job_id == first.job_id
            assert await fail(
                session, third, now=final_attempt, failure=Failure.HANDLER_ERROR, retry_at=retry_at
            )
        async with sessions.begin() as session:
            await enqueue_due_polls(session, retry_at - timedelta(seconds=1), 1)
            assert (await session.scalars(select(Job.id))).all() == [first.job_id]
            await enqueue_due_polls(session, retry_at, 1)
            source = await session.get(Source, source_id)
            assert source is not None and source.poll_job_id != first.job_id
            assert len((await session.scalars(select(Job.id))).all()) == 2
    finally:
        await engine.dispose()


@pytest.mark.postgres
async def test_polling_upgrade_keeps_existing_source_checkpoint(postgres_schema: Settings) -> None:
    run_cli(postgres_schema, "alembic", "upgrade", "0004_source_registry")
    engine = create_engine(postgres_schema)
    source_id = uuid4()
    try:
        async with create_sessions(engine).begin() as session:
            await session.execute(
                text("""
                    INSERT INTO sources (
                        id, adapter, external_id, display_name, url, kind, status, access,
                        permissions, poll_interval_seconds, cursor, policy_version,
                        observation_number, created_at
                    ) VALUES (
                        :id, 'rss', 'existing', 'Existing feed', 'https://example.test/feed',
                        'external', 'active', 'public', ARRAY['view'], 360, 'saved', 2, 0, now()
                    )
                """),
                {"id": source_id},
            )
        run_cli(postgres_schema, "alembic", "upgrade", "head")
        run_cli(postgres_schema, "alembic", "check")
        async with create_sessions(engine)() as session:
            source = await session.get(Source, source_id)
            assert source is not None
            assert (source.cursor, source.poll_interval_seconds, source.poll_job_id) == (
                "saved",
                360,
                None,
            )
    finally:
        await engine.dispose()


@pytest.mark.postgres
async def test_github_default_scheduled_poll_runs_once_a_day(
    source_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    await _editor(source_client)
    principal = await editor_principal(source_client, database_sessions)
    now = utc_now()
    kind = (SOURCE_REFRESH_KIND,)
    async with database_sessions.begin() as session:
        source = await register_source(
            session,
            SourceDraft(
                kind=SourceKind.DEVELOPMENT,
                adapter="github",
                external_id="106",
                display_name="Repository",
                url="https://github.com/AELEV/Repository/blob/main/CHANGELOG.md",
            ),
            principal=principal,
        )
        await update_source(session, source.id, SourceUpdate(access=SourceAccess.PUBLIC), principal)
        await set_source_enabled(session, source.id, True, principal, kind=SourceKind.DEVELOPMENT)
        await enqueue_due_polls(session, now, 1)
        first = await claim_next(session, now=now, lease_for=timedelta(minutes=1), kinds=kind)
        assert isinstance(first, Lease)
        assert await succeed(session, first, now=now)

    next_poll = now + timedelta(days=1)
    async with database_sessions.begin() as session:
        await enqueue_due_polls(session, next_poll - timedelta(seconds=1), 1)
        assert (await session.scalars(select(Job.id))).all() == [first.job_id]
        await enqueue_due_polls(session, next_poll, 1)
        second = await claim_next(
            session, now=next_poll, lease_for=timedelta(minutes=1), kinds=kind
        )
        assert isinstance(second, Lease) and second.job_id != first.job_id


@pytest.mark.postgres
async def test_final_successful_github_request_pauses_discovery_registration_and_worker(
    source_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _editor(source_client)
    principal = await editor_principal(source_client, database_sessions)
    reset_at = (utc_now() + timedelta(minutes=10)).replace(microsecond=0)
    wire_calls = []
    repositories = [
        {
            "id": 106,
            "name": "Example",
            "owner": {"login": "AELEV"},
            "private": False,
            "default_branch": "main",
        }
    ]

    async def transport(
        operation: CredentialScope,
        endpoint: str,
        *,
        before_request: Callable[[], Awaitable[None]],
        **_: object,
    ) -> ExternalResponse:
        assert operation.provider == "github"
        await before_request()
        wire_calls.append(endpoint)
        return ExternalResponse(
            status_code=200,
            content_type="application/json",
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(reset_at.timestamp())),
            },
            body=json.dumps(repositories).encode(),
            url=endpoint,
        )

    monkeypatch.setattr(source_sync, "request_external", transport)
    candidates, _ = await source_sync.discover_repositories(
        database_sessions, "AELEV", adapter="github", principal=principal
    )
    assert len(candidates) == 1
    source_id = candidates[0].id

    with pytest.raises(SourceRateLimited) as queued:
        await source_sync.resolve_repository(
            source_sync.repository_location("https://github.com/AELEV/Example"),
            sessions=database_sessions,
        )
    assert queued.value.retry_at == reset_at

    async with database_sessions.begin() as session:
        await update_source(session, source_id, SourceUpdate(access=SourceAccess.PUBLIC), principal)
        await set_source_enabled(session, source_id, True, principal, kind=SourceKind.DEVELOPMENT)

    batch = await run_batch(
        database_sessions,
        {SOURCE_REFRESH_KIND: PreparedHandler(prepare_source_refresh)},
        schedule_due=enqueue_due_polls,
    )
    assert (batch.claimed, batch.succeeded, batch.failed) == (1, 0, 1)
    assert wire_calls == ["https://api.github.com/users/AELEV/repos?type=owner&per_page=100&page=1"]
    async with database_sessions() as session:
        source = await get_source(session, source_id)
        assert source.cursor is None
        job = await session.get(Job, source.poll_job_id)
        assert job is not None and job.available_at == reset_at


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("status", "headers", "delay"),
    [
        (429, {}, 60),
        (429, {"Retry-After": "unknown", "X-RateLimit-Reset": "1"}, 60),
        (403, {"X-RateLimit-Remaining": "0"}, 60),
        (403, {"Retry-After": "75"}, 75),
    ],
)
async def test_github_retry_hints_and_fallback_are_durable_for_all_callers(
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    headers: dict[str, str],
    delay: int,
) -> None:
    now = utc_now()
    monkeypatch.setattr(source_sync, "utc_now", lambda: now)
    wire_calls = []

    async def transport(
        operation: CredentialScope,
        endpoint: str,
        *,
        before_request: Callable[[], Awaitable[None]],
        **_: object,
    ) -> ExternalResponse:
        assert operation.provider == "github"
        await before_request()
        wire_calls.append(endpoint)
        return ExternalResponse(status, None, headers, b"", endpoint)

    monkeypatch.setattr(source_sync, "request_external", transport)
    with pytest.raises(SourceRateLimited) as first:
        await source_sync.discover_repositories(database_sessions, "AELEV", adapter="github")
    retry_at = now + timedelta(seconds=delay)
    assert first.value.retry_at == retry_at

    with pytest.raises(SourceRateLimited) as second:
        await source_sync.resolve_repository(
            source_sync.repository_location("https://github.com/AELEV/Example"),
            sessions=database_sessions,
        )
    assert second.value.retry_at == retry_at
    assert len(wire_calls) == 1
