import asyncio
import hashlib
import hmac
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from conftest import run_cli
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine import inbound, worker
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.inbound import InboundSettings, WebhookCallback, build_inbound_router
from aelev_media_engine.inbound_models import InboundEvent, InboundTickBatch
from aelev_media_engine.job_handlers import JOB_HANDLERS, PROBE_KIND, database_probe
from aelev_media_engine.job_models import AttemptState, Job, JobAttempt, JobState
from aelev_media_engine.jobs import ExhaustedJob, Lease, claim_next, enqueue
from aelev_media_engine.worker import (
    BatchProgress,
    BatchResult,
    Clock,
    Handler,
    JobHandler,
    PreparedHandler,
    run_batch,
)

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
GITHUB_SECRET = "fixture-github-key"
TELEGRAM_SECRET = "fixture_telegram_token"
TICK_SECRET = "fixture-tick-key"
GITHUB_ID = "72d3162e-cc78-11e3-81ab-4c9367dc0958"


def _signature(secret: str, message: bytes) -> str:
    return f"sha256={hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()}"


def _github_headers(body: bytes, delivery: str = GITHUB_ID) -> dict[str, str]:
    return {
        "X-GitHub-Delivery": delivery,
        "X-GitHub-Event": "push",
        "X-Hub-Signature-256": _signature(GITHUB_SECRET, body),
    }


def _tick_headers(tick_id: str, *, drift: int = 0) -> dict[str, str]:
    timestamp = str(int(NOW.timestamp()) + drift)
    digest = hashlib.sha256(b"").hexdigest()
    message = f"v1\n{timestamp}\n{tick_id}\n{digest}".encode()
    return {
        "X-AELEV-Tick-ID": tick_id,
        "X-AELEV-Tick-Timestamp": timestamp,
        "X-AELEV-Tick-Signature": _signature(TICK_SECRET, message),
    }


def _settings() -> InboundSettings:
    return InboundSettings.model_validate(
        {
            "github_webhook_secret": GITHUB_SECRET,
            "telegram_webhook_secret": TELEGRAM_SECRET,
            "tick_secret": TICK_SECRET,
            "webhook_max_bytes": 128,
            "tick_max_jobs": 1,
            "tick_max_seconds": 2,
        }
    )


@asynccontextmanager
async def _client(
    inbound: InboundSettings,
    database: Settings | None = None,
    *,
    github_callback: WebhookCallback | None = None,
    clock: Clock = lambda: NOW,
    job_handlers: Mapping[str, JobHandler] = JOB_HANDLERS,
    refresh_adapters: Callable[[], None] | None = None,
) -> AsyncIterator[AsyncClient]:
    configured = database or Settings(
        database_url=SecretStr("postgresql://fixture@127.0.0.1:1/unreachable")
    )
    engine = create_engine(configured)
    try:
        app = FastAPI()
        app.include_router(
            build_inbound_router(
                create_sessions(engine),
                inbound,
                clock=clock,
                job_handlers=job_handlers,
                webhook_callbacks={"github": github_callback} if github_callback else None,
                refresh_adapters=refresh_adapters,
            )
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client
    finally:
        await engine.dispose()


async def test_mounted_webhooks_load_from_inbound_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "mounted_inbound_fixture"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "inbound.py").write_text(
        """
INBOUND_ENVIRONMENT = {"fixture_secret": "AELEV_MEDIA_TEST_INBOUND_SECRET"}

def register_inbound(router, sessions, settings, **options):
    @router.get("/webhooks/fixture")
    async def webhook():
        return {"configured": settings.adapter_secret("fixture_secret") is not None}
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("AELEV_MEDIA_ADAPTERS_DIR", str(tmp_path))
    monkeypatch.setenv("AELEV_MEDIA_TEST_INBOUND_SECRET", "fixture")
    async with _client(InboundSettings.from_environment()) as client:
        assert (await client.get("/webhooks/fixture")).status_code == 404

    monkeypatch.setenv("AELEV_MEDIA_INBOUND_ADAPTERS_DIR", str(tmp_path))
    async with _client(InboundSettings.from_environment()) as client:
        result = await client.get("/webhooks/fixture")
        assert result.status_code == 200, result.text
        assert result.json() == {"configured": True}


@pytest.mark.parametrize(
    "url",
    ("/webhooks/github", "/webhooks/telegram", "/internal/tick"),
)
async def test_unconfigured_endpoints_fail_closed(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("AELEV_MEDIA_GITHUB_WEBHOOK_SECRET", "")
    monkeypatch.setenv("AELEV_MEDIA_TELEGRAM_WEBHOOK_SECRET", "")
    monkeypatch.setenv("AELEV_MEDIA_TICK_SECRET", "")
    inbound = InboundSettings.from_environment()
    assert inbound.adapter_secret("github_webhook_secret") is None
    assert inbound.adapter_secret("telegram_webhook_secret") is None
    assert inbound.tick_secret is None
    async with _client(inbound) as client:
        assert (await client.post(url)).status_code == 503


async def test_github_authenticates_exact_bytes_and_rejects_duplicate_signature_headers() -> None:
    body = b'{"ref": "refs/heads/main"}'
    headers = _github_headers(body)
    changed = b'{"ref":"refs/heads/main"}'
    duplicated = list(headers.items()) + [("X-Hub-Signature-256", headers["X-Hub-Signature-256"])]
    async with _client(_settings()) as client:
        assert (
            await client.post("/webhooks/github", content=changed, headers=headers)
        ).status_code == 401
        assert (
            await client.post("/webhooks/github", content=body, headers=duplicated)
        ).status_code == 401
        assert (await client.post("/webhooks/github", content=body)).status_code == 401


async def test_github_requires_delivery_metadata_after_authentication() -> None:
    body = b"{}"
    headers = _github_headers(body, delivery="not-a-guid")
    async with _client(_settings()) as client:
        response = await client.post("/webhooks/github", content=body, headers=headers)
    assert response.status_code == 400


async def test_github_enforces_size_on_chunked_request() -> None:
    async def stream() -> AsyncIterator[bytes]:
        yield b"a" * 64
        yield b"b" * 65

    async with _client(_settings()) as client:
        response = await client.post(
            "/webhooks/github", content=stream(), headers=_github_headers(b"a" * 64 + b"b" * 65)
        )
    assert response.status_code == 413


async def test_webhook_returns_timeout_for_slow_body(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow_body() -> AsyncIterator[bytes]:
        await asyncio.sleep(1)
        yield b"{}"

    monkeypatch.setattr(inbound, "BODY_TIMEOUT_SECONDS", 0.01)
    async with _client(_settings()) as client:
        response = await client.post(
            "/webhooks/github", content=slow_body(), headers=_github_headers(b"{}")
        )
    assert response.status_code == 408


async def test_telegram_rejects_wrong_secret_before_parsing_body() -> None:
    async with _client(_settings()) as client:
        response = await client.post(
            "/webhooks/telegram",
            content=b"invalid JSON",
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
        )
    assert response.status_code == 401


@pytest.mark.parametrize("body", (b"[]", b"invalid", b'{"update_id":true}', b'{"update_id":0}'))
async def test_telegram_rejects_invalid_update_id(body: bytes) -> None:
    async with _client(_settings()) as client:
        response = await client.post(
            "/webhooks/telegram",
            content=body,
            headers={"X-Telegram-Bot-Api-Secret-Token": TELEGRAM_SECRET},
        )
    assert response.status_code == 400


@pytest.mark.parametrize("drift", (-301, 301))
async def test_tick_rejects_timestamp_outside_window(drift: int) -> None:
    async with _client(_settings()) as client:
        response = await client.post(
            "/internal/tick", headers=_tick_headers(str(uuid4()), drift=drift)
        )
    assert response.status_code == 401


async def test_tick_rejects_noncanonical_id_bad_signature_and_nonempty_body() -> None:
    valid_id = "72d3162e-cc78-11e3-81ab-4c9367dc0958"
    headers = _tick_headers(valid_id)
    changed = {**headers, "X-AELEV-Tick-Timestamp": str(int(NOW.timestamp()) + 1)}
    async with _client(_settings()) as client:
        assert (
            await client.post("/internal/tick", headers=_tick_headers(valid_id.upper()))
        ).status_code == 401
        assert (await client.post("/internal/tick", headers=changed)).status_code == 401
        assert (
            await client.post("/internal/tick", headers=headers, content=b"{}")
        ).status_code == 400


@pytest.mark.postgres
async def test_webhooks_store_only_metadata_and_deduplicate_by_provider_id(
    migrated_schema: Settings,
) -> None:
    github = '{"ref": "ветка"}'.encode()
    telegram = '{"update_id": 1234, "message":{"text":"пример"}}'.encode()
    token_header = {"X-Telegram-Bot-Api-Secret-Token": TELEGRAM_SECRET}
    async with _client(_settings(), migrated_schema) as client:
        first_github = await client.post(
            "/webhooks/github", content=github, headers=_github_headers(github)
        )
        repeated_github = await client.post(
            "/webhooks/github", content=github, headers=_github_headers(github, GITHUB_ID.upper())
        )
        first_telegram = await client.post(
            "/webhooks/telegram", content=telegram, headers=token_header
        )
        repeated_telegram = await client.post(
            "/webhooks/telegram", content=b'{"update_id":1234}', headers=token_header
        )
        assert (first_github.status_code, first_github.json()) == (202, {"status": "accepted"})
        assert (first_telegram.status_code, first_telegram.json()) == (202, {"status": "accepted"})
        assert (repeated_github.status_code, repeated_github.json()) == (
            200,
            {"status": "duplicate"},
        )
        assert (repeated_telegram.status_code, repeated_telegram.json()) == (
            200,
            {"status": "duplicate"},
        )

    engine = create_engine(migrated_schema)
    try:
        async with create_sessions(engine)() as session:
            saved = (await session.scalars(select(InboundEvent))).all()
        actual = {
            (event.provider, event.external_id, event.event_name, event.body_sha256)
            for event in saved
        }
        assert actual == {
            ("github", GITHUB_ID, "push", hashlib.sha256(github).hexdigest()),
            ("telegram", "1234", "update", hashlib.sha256(telegram).hexdigest()),
        }
        assert all(event.accepted_at == NOW for event in saved)
        expected_fields = {
            "id",
            "provider",
            "external_id",
            "event_name",
            "body_sha256",
            "accepted_at",
        }
        assert set(InboundEvent.__table__.columns.keys()) == expected_fields
    finally:
        await engine.dispose()


@pytest.mark.postgres
async def test_webhook_and_callback_roll_back_together(migrated_schema: Settings) -> None:
    deliveries = 0
    body = b'{"ref":"refs/heads/main"}'

    async def ingest(session: AsyncSession, event: str, payload: bytes, now: datetime) -> None:
        nonlocal deliveries
        deliveries += 1
        assert (event, payload, now) == ("push", body, NOW)
        await enqueue(
            session, kind=PROBE_KIND, idempotency_key=f"callback-{deliveries}", payload={}, now=now
        )
        if deliveries == 1:
            raise HTTPException(503, "Источник временно недоступен")

    async with _client(_settings(), migrated_schema, github_callback=ingest) as client:
        failed = await client.post("/webhooks/github", content=body, headers=_github_headers(body))
        retry = await client.post("/webhooks/github", content=body, headers=_github_headers(body))
        replay = await client.post("/webhooks/github", content=body, headers=_github_headers(body))
    assert (failed.status_code, retry.status_code, replay.status_code) == (503, 202, 200)
    assert retry.json() == {"status": "accepted"}
    assert replay.json() == {"status": "duplicate"}
    assert deliveries == 2

    engine = create_engine(migrated_schema)
    try:
        async with create_sessions(engine)() as session:
            assert (await session.scalars(select(Job.idempotency_key))).all() == ["callback-2"]
            assert (await session.scalars(select(InboundEvent.external_id))).all() == [GITHUB_ID]
    finally:
        await engine.dispose()


@pytest.mark.postgres
async def test_concurrent_tick_replay_runs_only_one_bounded_batch(
    migrated_schema: Settings,
) -> None:
    refreshes = 0

    def refresh_adapters() -> None:
        nonlocal refreshes
        refreshes += 1

    engine = create_engine(migrated_schema)
    sessions = create_sessions(engine)
    try:
        async with sessions.begin() as session:
            for key in ("probe-first", "probe-second"):
                await enqueue(session, kind=PROBE_KIND, idempotency_key=key, payload={}, now=NOW)
        headers = _tick_headers(str(uuid4()), drift=-300)
        async with _client(
            _settings(), migrated_schema, refresh_adapters=refresh_adapters
        ) as client:
            assert (await client.post("/internal/tick")).status_code == 401
            assert refreshes == 0
            first, concurrent = await asyncio.gather(
                client.post("/internal/tick", headers=headers),
                client.post("/internal/tick", headers=headers),
            )
        assert first.status_code == concurrent.status_code == 200
        assert refreshes == 1
        replies = sorted((first.json(), concurrent.json()), key=lambda value: value["status"])
        assert replies == [
            {
                "status": "duplicate",
                "claimed": 0,
                "succeeded": 0,
                "failed": 0,
                "exhausted": 0,
                "lost_lease": 0,
                "timed_out": False,
            },
            {
                "status": "processed",
                "claimed": 1,
                "succeeded": 1,
                "failed": 0,
                "exhausted": 0,
                "lost_lease": 0,
                "timed_out": False,
            },
        ]
        async with sessions() as session:
            states = sorted((await session.scalars(select(Job.state))).all())
            assert states == [JobState.QUEUED, JobState.SUCCEEDED]
            saved = (await session.scalars(select(InboundEvent))).one()
            assert saved.external_id == headers["X-AELEV-Tick-ID"]
            assert saved.provider == "tick"
    finally:
        await engine.dispose()


async def _prepare_probes(sessions: async_sessionmaker[AsyncSession], count: int) -> None:
    async with sessions.begin() as session:
        for index in range(count):
            await enqueue(
                session, kind=PROBE_KIND, idempotency_key=f"probe-{index}", payload={}, now=NOW
            )


async def _progress(sessions: async_sessionmaker[AsyncSession]) -> InboundTickBatch:
    async with sessions() as session:
        return (await session.scalars(select(InboundTickBatch))).one()


@pytest.mark.postgres
async def test_tick_resumes_unfinished_batch_without_resetting_its_limit(
    migrated_schema: Settings,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _prepare_probes(database_sessions, 3)
    original_claim = claim_next
    attempts = 0

    async def interrupt_second_claim(*args: Any, **kwargs: Any) -> Lease | ExhaustedJob | None:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise SQLAlchemyError("controlled connection failure after first step")
        return await original_claim(*args, **kwargs)

    monkeypatch.setattr(worker, "claim_next", interrupt_second_claim)
    headers = _tick_headers(str(uuid4()))
    settings = _settings().model_copy(update={"tick_max_jobs": 2})
    async with _client(settings, migrated_schema) as client:
        interrupted = await client.post("/internal/tick", headers=headers)
        assert interrupted.status_code == 503, interrupted.text
        progress = await _progress(database_sessions)
        assert progress.jobs_left == 1 and progress.lease_token is None
        assert progress.completed_at is None
        retried = await client.post("/internal/tick", headers=headers)
        replay = await client.post("/internal/tick", headers=headers)
    assert retried.status_code == replay.status_code == 200
    assert (retried.json()["status"], retried.json()["succeeded"]) == ("processed", 1)
    assert replay.json()["status"] == "duplicate"
    assert (await _progress(database_sessions)).completed_at == NOW
    async with database_sessions() as session:
        states = (await session.scalars(select(Job.state))).all()
        assert (states.count(JobState.SUCCEEDED), states.count(JobState.QUEUED)) == (2, 1)
        assert (await session.scalars(select(InboundEvent.external_id))).all() == [
            headers["X-AELEV-Tick-ID"]
        ]


@pytest.mark.parametrize("ready_jobs", [0, 2])
@pytest.mark.postgres
async def test_tick_completed_before_lost_http_acknowledgment_is_duplicate(
    migrated_schema: Settings,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    ready_jobs: int,
) -> None:
    await _prepare_probes(database_sessions, ready_jobs)
    original_batch = run_batch
    called = 0

    async def lose_result_after_commit(*args: Any, **kwargs: Any) -> BatchResult:
        nonlocal called
        called += 1
        result = await original_batch(*args, **kwargs)
        assert result.succeeded == min(ready_jobs, 1)
        raise SQLAlchemyError("controlled failure reading committed result")

    monkeypatch.setattr(inbound, "run_batch", lose_result_after_commit)
    headers = _tick_headers(str(uuid4()))
    async with _client(_settings(), migrated_schema) as client:
        assert (await client.post("/internal/tick", headers=headers)).status_code == 503
        completed = await _progress(database_sessions)
        assert (completed.completed_at, completed.jobs_left, completed.lease_token) == (
            NOW,
            0,
            None,
        )
        if ready_jobs == 0:
            await _prepare_probes(database_sessions, 1)
        retried = await client.post("/internal/tick", headers=headers)
    assert retried.status_code == 200 and retried.json()["status"] == "duplicate"
    assert retried.json()["claimed"] == 0 and called == 1
    async with database_sessions() as session:
        states = (await session.scalars(select(Job.state))).all()
        assert states.count(JobState.QUEUED) == 1
        assert states.count(JobState.SUCCEEDED) == min(ready_jobs, 1)


@pytest.mark.postgres
async def test_tick_progress_failure_preserves_the_job_lease_and_recovers_after_expiry(
    migrated_schema: Settings,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _prepare_probes(database_sessions, 1)
    original_checkpoint = inbound._checkpoint_tick
    now = NOW
    fail_once = True

    async def fail_before_commit(*args: Any, **kwargs: Any) -> None:
        nonlocal fail_once
        await original_checkpoint(*args, **kwargs)
        if args[2] is BatchProgress.STEP and fail_once:
            fail_once = False
            raise SQLAlchemyError("controlled rollback of outcome and tick checkpoint")

    monkeypatch.setattr(inbound, "_checkpoint_tick", fail_before_commit)
    tick_id = str(uuid4())
    async with _client(_settings(), migrated_schema, clock=lambda: now) as client:
        assert (
            await client.post("/internal/tick", headers=_tick_headers(tick_id))
        ).status_code == 503
        progress = await _progress(database_sessions)
        assert (progress.completed_at, progress.jobs_left, progress.lease_token) == (None, 1, None)
        async with database_sessions() as session:
            job = (await session.scalars(select(Job))).one()
            assert (job.state, job.attempts) == (JobState.RUNNING, 1)
            assert job.lease_expires_at == NOW + timedelta(seconds=60)
        now = NOW + timedelta(seconds=61)
        retry = await client.post("/internal/tick", headers=_tick_headers(tick_id, drift=61))
        assert retry.status_code == 200 and retry.json()["succeeded"] == 1
    async with database_sessions() as session:
        job = (await session.scalars(select(Job))).one()
        assert (job.state, job.attempts) == (JobState.SUCCEEDED, 2)


@pytest.mark.postgres
async def test_tick_busy_response_and_reacquisition_after_abandonment(
    migrated_schema: Settings,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _prepare_probes(database_sessions, 1)
    original_batch = run_batch
    started = asyncio.Event()
    now = NOW

    async def delayed_claim(*args: Any, **kwargs: Any) -> BatchResult:
        nonlocal now
        if not started.is_set():
            now += timedelta(seconds=1.25)
        return await original_batch(*args, **kwargs)

    async def paused_handler(session: AsyncSession, lease: Lease) -> None:
        if not started.is_set():
            started.set()
            await asyncio.Future[None]()
        await database_probe(session, lease)

    monkeypatch.setattr(inbound, "run_batch", delayed_claim)
    monkeypatch.setattr(inbound, "_TICK_REPLAY_WAIT_SECONDS", 0.05)
    tick_id = str(uuid4())
    async with _client(
        _settings(), migrated_schema, clock=lambda: now, job_handlers={PROBE_KIND: paused_handler}
    ) as client:
        active = asyncio.create_task(client.post("/internal/tick", headers=_tick_headers(tick_id)))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            now = NOW + timedelta(seconds=3.5)
            busy = await client.post("/internal/tick", headers=_tick_headers(tick_id))
            assert busy.status_code == 503 and "уже обрабатывается" in busy.json()["detail"]
            assert busy.headers["Retry-After"] == "58"
        finally:
            active.cancel()
            with pytest.raises(asyncio.CancelledError):
                await active
        abandoned = await _progress(database_sessions)
        assert abandoned.lease_expires_at == NOW + timedelta(seconds=61.25)
        assert abandoned.completed_at is None
        now += timedelta(seconds=int(busy.headers["Retry-After"]))
        retry = await client.post(
            "/internal/tick", headers=_tick_headers(tick_id, drift=int((now - NOW).total_seconds()))
        )
    assert retry.status_code == 200 and retry.json()["succeeded"] == 1
    assert (await _progress(database_sessions)).completed_at == now
    async with database_sessions() as session:
        attempts = (await session.scalars(select(JobAttempt).order_by(JobAttempt.number))).all()
        assert [attempt.state for attempt in attempts] == [
            AttemptState.EXPIRED,
            AttemptState.SUCCEEDED,
        ]


@pytest.mark.postgres
async def test_tick_time_limit_acknowledges_partial_batch_without_changing_job_lease(
    migrated_schema: Settings, database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await _prepare_probes(database_sessions, 1)

    async def wait_on_provider(
        _sessions: async_sessionmaker[AsyncSession], _lease: Lease
    ) -> Handler:
        await asyncio.Future[None]()
        raise AssertionError("provider fixture must time out")

    headers = _tick_headers(str(uuid4()))
    settings = _settings().model_copy(update={"tick_max_seconds": 0.2})
    async with _client(
        settings, migrated_schema, job_handlers={PROBE_KIND: PreparedHandler(wait_on_provider)}
    ) as client:
        timed_out = await client.post("/internal/tick", headers=headers)
        replay = await client.post("/internal/tick", headers=headers)
    assert timed_out.status_code == replay.status_code == 200
    assert timed_out.json()["timed_out"] is True and timed_out.json()["claimed"] == 1
    assert replay.json()["status"] == "duplicate"
    async with database_sessions() as session:
        job = (await session.scalars(select(Job))).one()
        assert job.state == JobState.RUNNING and job.lease_expires_at == NOW + timedelta(seconds=60)


@pytest.mark.postgres
async def test_pre_upgrade_tick_stays_duplicate(postgres_schema: Settings) -> None:
    run_cli(postgres_schema, "alembic", "upgrade", "0010_translation_approval")
    engine = create_engine(postgres_schema)
    sessions = create_sessions(engine)
    tick_id = str(uuid4())
    try:
        await _prepare_probes(sessions, 1)
        async with sessions.begin() as session:
            session.add(
                InboundEvent(
                    id=uuid4(),
                    provider="tick",
                    external_id=tick_id,
                    event_name="tick",
                    body_sha256=inbound.EMPTY_BODY_SHA256,
                    accepted_at=NOW,
                )
            )
        run_cli(postgres_schema, "alembic", "upgrade", "head")
        run_cli(postgres_schema, "alembic", "check")
        async with _client(_settings(), postgres_schema) as client:
            replay = await client.post("/internal/tick", headers=_tick_headers(tick_id))
        assert replay.status_code == 200 and replay.json()["status"] == "duplicate"
        async with sessions() as session:
            assert (await session.scalars(select(InboundTickBatch.event_id))).all() == []
            assert (await session.scalars(select(Job.state))).all() == [JobState.QUEUED]
    finally:
        await engine.dispose()
