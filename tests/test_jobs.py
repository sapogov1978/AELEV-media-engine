import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.job_models import AttemptState, Job, JobAttempt, JobState
from aelev_media_engine.jobs import (
    ExhaustedJob,
    Failure,
    IdempotencyConflict,
    Lease,
    as_utc,
    claim_next,
    enqueue,
    fail,
    renew_lease,
    retry_delay,
    succeed,
)
from aelev_media_engine.worker import Handler, InvalidJobPayload, PreparedHandler, run_batch

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
LEASE_DURATION = timedelta(seconds=10)
KIND = "test.effect"

type Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
async def sessions(migrated_schema: Settings) -> AsyncIterator[Sessions]:
    engine = create_engine(migrated_schema)
    try:
        yield create_sessions(engine)
    finally:
        await engine.dispose()


async def put_job(
    sessions: Sessions,
    key: str,
    *,
    available_at: datetime = NOW,
    max_attempts: int = 3,
) -> UUID:
    async with sessions.begin() as session:
        return (
            await enqueue(
                session,
                kind=KIND,
                idempotency_key=key,
                payload={},
                now=NOW,
                available_at=available_at,
                max_attempts=max_attempts,
            )
        ).id


async def take_job(sessions: Sessions, *, now: datetime = NOW) -> Lease | ExhaustedJob | None:
    async with sessions.begin() as session:
        return await claim_next(session, now=now, lease_for=LEASE_DURATION, kinds={KIND})


async def job_state(sessions: Sessions, job_id: UUID) -> JobState:
    async with sessions() as session:
        return (await session.scalars(select(Job.state).where(Job.id == job_id))).one()


def test_clock_and_retry_bounds() -> None:
    with pytest.raises(ValueError, match="часовой пояс"):
        as_utc(datetime(2026, 12, 1))
    assert as_utc(NOW) == NOW
    assert retry_delay(1) == timedelta(seconds=1)
    assert retry_delay(2) == timedelta(seconds=2)
    assert retry_delay(20) == timedelta(seconds=300)


@pytest.mark.postgres
async def test_enqueue_uses_the_outer_transaction(sessions: Sessions) -> None:
    with pytest.raises(RuntimeError, match="отмена транзакции"):
        async with sessions.begin() as session:
            await enqueue(session, kind=KIND, idempotency_key="rollback", payload={}, now=NOW)
            raise RuntimeError("отмена транзакции")
    async with sessions() as session:
        assert await session.scalar(select(func.count(Job.id))) == 0


@pytest.mark.postgres
async def test_enqueue_serializes_concurrent_duplicates_with_scope(sessions: Sessions) -> None:
    first, second = await asyncio.gather(put_job(sessions, "same"), put_job(sessions, "same"))
    assert first == second
    async with sessions.begin() as session:
        different_kind = await enqueue(
            session, kind="test.other_kind", idempotency_key="same", payload={}, now=NOW
        )
    assert different_kind.id != first and different_kind.created
    with pytest.raises(IdempotencyConflict, match="другие данные"):
        async with sessions.begin() as session:
            await enqueue(
                session, kind=KIND, idempotency_key="same", payload={"new": True}, now=NOW
            )


@pytest.mark.postgres
async def test_claim_skips_locked_job_and_future_job(sessions: Sessions) -> None:
    first = await put_job(sessions, "first", available_at=NOW - timedelta(seconds=1))
    second = await put_job(sessions, "second")
    await put_job(sessions, "future", available_at=NOW + timedelta(seconds=1))
    async with sessions.begin() as lock_session:
        initial = await claim_next(lock_session, now=NOW, lease_for=LEASE_DURATION, kinds={KIND})
        assert isinstance(initial, Lease) and initial.job_id == first
        async with asyncio.timeout(1):
            independent = await take_job(sessions)
        assert isinstance(independent, Lease) and independent.job_id == second
    assert await take_job(sessions) is None


@pytest.mark.postgres
async def test_expired_attempt_is_reclaimed_with_new_token(sessions: Sessions) -> None:
    job_id = await put_job(sessions, "expired")
    old = await take_job(sessions)
    assert isinstance(old, Lease)
    assert await take_job(sessions, now=NOW + timedelta(seconds=9)) is None

    expires = NOW + LEASE_DURATION
    async with sessions.begin() as session:
        assert await renew_lease(session, old, now=expires, lease_for=LEASE_DURATION) is None
        assert not await succeed(session, old, now=expires)
    new = await take_job(sessions, now=expires)
    assert isinstance(new, Lease) and new.job_id == job_id and new.token != old.token
    async with sessions.begin() as session:
        assert await renew_lease(session, old, now=expires, lease_for=LEASE_DURATION) is None
        assert not await fail(session, old, now=expires, failure=Failure.HANDLER_ERROR)
        assert await succeed(session, new, now=expires)
    async with sessions() as session:
        states = (
            await session.scalars(
                select(JobAttempt.state)
                .where(JobAttempt.job_id == job_id)
                .order_by(JobAttempt.number)
            )
        ).all()
    assert states == [AttemptState.EXPIRED, AttemptState.SUCCEEDED]
    assert await job_state(sessions, job_id) == JobState.SUCCEEDED


@pytest.mark.postgres
async def test_expired_attempt_precedes_older_queue_without_bypassing_priority(
    sessions: Sessions,
) -> None:
    interrupted = await put_job(sessions, "interrupted")
    claim = await take_job(sessions)
    assert isinstance(claim, Lease)
    older = await put_job(sessions, "waiting", available_at=NOW - timedelta(hours=3))
    async with sessions.begin() as session:
        urgent = await enqueue(
            session, kind="test.urgent", idempotency_key="urgent", payload={}, now=NOW
        )
        first = await claim_next(
            session,
            now=claim.expires_at,
            lease_for=LEASE_DURATION,
            kinds={KIND, "test.urgent"},
            background_kinds={KIND},
        )
        assert isinstance(first, Lease) and first.job_id == urgent.id
    # В следующую короткую порцию помещается только одна попытка.
    recovered = await take_job(sessions, now=claim.expires_at)
    assert isinstance(recovered, Lease)
    assert recovered.job_id == interrupted and recovered.token != claim.token
    assert await job_state(sessions, older) == JobState.QUEUED
    async with sessions.begin() as session:
        assert not await succeed(session, claim, now=claim.expires_at)
        assert await succeed(session, recovered, now=claim.expires_at)


@pytest.mark.postgres
async def test_lease_loss_cancels_pending_preparation_without_overwriting_a_new_attempt(
    sessions: Sessions,
) -> None:
    job_id = await put_job(sessions, "reclaimed")
    duration = timedelta(seconds=0.6)
    stopped = asyncio.Event()

    async def prepare(_sessions: Sessions, lease: Lease) -> Handler:
        try:
            reclaimed = await take_job(sessions, now=lease.expires_at)
            assert isinstance(reclaimed, Lease) and reclaimed.token != lease.token
            await asyncio.Future[None]()
            raise AssertionError("Потерянная попытка не может сохранить ответ")
        finally:
            stopped.set()

    async with asyncio.timeout(3):
        result = await run_batch(
            sessions,
            {KIND: PreparedHandler(prepare, wait_for_result=True)},
            max_jobs=1,
            lease_for=duration,
            clock=lambda: NOW,
        )
    assert result.lost_lease == 1 and stopped.is_set()
    async with sessions() as session:
        job = await session.get_one(Job, job_id)
        assert job.state == JobState.RUNNING and job.attempts == 2


@pytest.mark.postgres
async def test_retry_preserves_backoff_and_goes_to_dead_letter(sessions: Sessions) -> None:
    job_id = await put_job(sessions, "retries", max_attempts=2)
    first = await take_job(sessions)
    assert isinstance(first, Lease)
    async with sessions.begin() as session:
        assert await fail(session, first, now=NOW, failure=Failure.HANDLER_ERROR)
    assert await take_job(sessions) is None

    retry_at = NOW + retry_delay(1)
    second = await take_job(sessions, now=retry_at)
    assert isinstance(second, Lease) and second.token != first.token
    async with sessions.begin() as session:
        assert await fail(session, second, now=retry_at, failure=Failure.HANDLER_ERROR)
    assert await job_state(sessions, job_id) == JobState.DEAD_LETTER
    assert await take_job(sessions, now=retry_at + LEASE_DURATION) is None


@pytest.mark.postgres
async def test_last_expired_attempt_is_closed_without_an_extra_claim(sessions: Sessions) -> None:
    job_id = await put_job(sessions, "last", max_attempts=1)
    assert isinstance(await take_job(sessions), Lease)
    assert await take_job(sessions, now=NOW + LEASE_DURATION) == ExhaustedJob(job_id)
    assert await job_state(sessions, job_id) == JobState.DEAD_LETTER


@pytest.mark.postgres
async def test_timeout_rolls_back_handler_and_lease_is_recoverable(sessions: Sessions) -> None:
    job_id = await put_job(sessions, "long")
    async with sessions.begin() as session:
        await session.execute(text("CREATE TABLE test_effects (id uuid PRIMARY KEY)"))

    inserted = asyncio.Event()

    async def long_handler(session: AsyncSession, lease: Lease) -> None:
        await session.execute(text("INSERT INTO test_effects VALUES (:id)"), {"id": lease.job_id})
        inserted.set()
        await asyncio.sleep(10)

    result = await run_batch(
        sessions,
        {KIND: long_handler},
        max_jobs=1,
        max_seconds=0.75,
        lease_for=LEASE_DURATION,
        clock=lambda: NOW,
    )
    assert inserted.is_set() and result.timed_out and result.claimed == 1
    async with sessions() as session:
        assert await session.scalar(text("SELECT count(*) FROM test_effects")) == 0
    assert await job_state(sessions, job_id) == JobState.RUNNING

    async def finished_handler(session: AsyncSession, lease: Lease) -> None:
        await session.execute(text("INSERT INTO test_effects VALUES (:id)"), {"id": lease.job_id})

    completed = await run_batch(
        sessions,
        {KIND: finished_handler},
        max_jobs=1,
        lease_for=LEASE_DURATION,
        clock=lambda: NOW + LEASE_DURATION,
    )
    assert completed.succeeded == 1
    assert await job_state(sessions, job_id) == JobState.SUCCEEDED
    async with sessions() as session:
        assert await session.scalar(text("SELECT count(*) FROM test_effects")) == 1


@pytest.mark.postgres
async def test_permanent_job_failure_is_not_retried(sessions: Sessions) -> None:
    job_id = await put_job(sessions, "invalid")

    async def invalid(_session: AsyncSession, _lease: Lease) -> None:
        raise InvalidJobPayload("заведомо некорректная задача")

    result = await run_batch(sessions, {KIND: invalid}, clock=lambda: NOW)
    assert result.failed == result.claimed == 1
    assert await job_state(sessions, job_id) == JobState.DEAD_LETTER


@pytest.mark.postgres
async def test_short_tick_reads_sources_before_bulk_reselection(sessions: Sessions) -> None:
    from aelev_media_engine.editorial.development_news import RESELECT_NEWS_KIND
    from aelev_media_engine.scheduling import BACKGROUND_KINDS
    from aelev_media_engine.source_sync import SOURCE_REFRESH_KIND

    handled = []

    async def record(session: AsyncSession, lease: Lease) -> None:
        handled.append(lease.kind)

    async with sessions.begin() as session:
        for kind, when in [
            (RESELECT_NEWS_KIND, NOW - timedelta(hours=4)),
            (SOURCE_REFRESH_KIND, NOW),
        ]:
            await enqueue(session, kind=kind, idempotency_key="single", payload={}, now=when)
    for _ in range(2):
        await run_batch(
            sessions,
            {SOURCE_REFRESH_KIND: record, RESELECT_NEWS_KIND: record},
            background_kinds=BACKGROUND_KINDS,
            max_jobs=1,
            clock=lambda: NOW,
        )
    assert handled == [SOURCE_REFRESH_KIND, RESELECT_NEWS_KIND]
