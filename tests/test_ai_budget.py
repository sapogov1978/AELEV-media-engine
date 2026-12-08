import asyncio
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from conftest import run_cli
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.ai.budget import (
    AiBudget,
    AiUsage,
    AiUsageState,
    BudgetReservation,
    BudgetSettlementConflict,
    monthly_ai_usage,
)
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import Failure, Lease, claim_next, enqueue, fail

pytestmark = pytest.mark.postgres
_NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)
_NEXT_MONTH = datetime(2027, 1, 1, tzinfo=UTC)


async def _reserve(
    budget: AiBudget,
    amount: int,
    *,
    task: str = "translation",
    now: datetime = _NOW,
) -> BudgetReservation:
    return await budget.reserve(
        task=task,
        model="model-v1",
        prompt_version="v2",
        schema_version=1,
        maximum_microusd=amount,
        now=now,
    )


async def test_tracks_known_and_unknown_costs_and_settles_idempotently(
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    budget = AiBudget(database_sessions)
    first = await _reserve(budget, 40)

    await budget.settle(first, input_tokens=70, output_tokens=18, actual_microusd=30)
    await budget.settle(first, input_tokens=70, output_tokens=18, actual_microusd=30)
    with pytest.raises(BudgetSettlementConflict):
        await budget.settle(first, input_tokens=70, output_tokens=19, actual_microusd=30)
    with pytest.raises(BudgetSettlementConflict):
        await budget.cancel_unbilled(first)
    second = await _reserve(budget, 20)
    unbilled = await _reserve(budget, 50, task="fact_check")
    await budget.cancel_unbilled(unbilled)
    await budget.cancel_unbilled(unbilled)
    with pytest.raises(BudgetSettlementConflict):
        await budget.settle(unbilled, input_tokens=0, output_tokens=0, actual_microusd=0)
    no_price = await budget.reserve(
        task="fact_check",
        model="provider/text",
        prompt_version="v2",
        schema_version=1,
        maximum_microusd=None,
        now=_NOW,
    )
    await budget.settle(no_price, input_tokens=10, output_tokens=3, actual_microusd=None)

    async with database_sessions() as session:
        paid = await session.get(AiUsage, first.id)
        pending = await session.get(AiUsage, second.id)
        cancelled = await session.get(AiUsage, unbilled.id)
        assert paid is not None and paid.status == AiUsageState.SETTLED
        assert (paid.model, paid.prompt_version, paid.schema_version) == ("model-v1", "v2", 1)
        assert (paid.maximum_microusd, paid.actual_microusd) == (40, 30)
        assert (paid.input_tokens, paid.output_tokens) == (70, 18)
        assert pending is not None and pending.status == AiUsageState.RESERVED
        assert pending.actual_microusd is None and pending.settled_at is None
        assert cancelled is not None and cancelled.status == AiUsageState.CANCELLED
        assert cancelled.actual_microusd == 0 and cancelled.input_tokens is None
        unknown = await session.get(AiUsage, no_price.id)
        assert unknown is not None and unknown.status == AiUsageState.SETTLED
        assert unknown.actual_microusd is None and unknown.input_tokens == 10
        usage = await monthly_ai_usage(session, _NOW)
        assert (usage.spent_microusd, usage.reserved_microusd, usage.unpriced_calls) == (30, 20, 1)
        assert await session.scalar(select(func.count()).select_from(AiUsage)) == 4


async def test_concurrent_workers_and_restarted_worker_share_reserved_budget(
    database_sessions: async_sessionmaker[AsyncSession], migrated_schema: Settings
) -> None:
    first = AiBudget(database_sessions)
    second_engine = create_engine(migrated_schema)
    try:
        second = AiBudget(create_sessions(second_engine))
        start = asyncio.Event()

        async def attempt(budget: AiBudget) -> BudgetReservation:
            await start.wait()
            return await _reserve(budget, 20)

        tasks = [
            asyncio.create_task(attempt(first if index % 2 == 0 else second)) for index in range(12)
        ]
        start.set()
        assert len({reservation.id for reservation in await asyncio.gather(*tasks)}) == 12
    finally:
        await second_engine.dispose()

    restarted_engine = create_engine(migrated_schema)
    try:
        sessions = create_sessions(restarted_engine)
        await _reserve(AiBudget(sessions), 1)
        async with sessions() as session:
            assert (await monthly_ai_usage(session, _NOW)).reserved_microusd == 241
    finally:
        await restarted_engine.dispose()


async def test_utc_month_resets_and_preserves_late_and_over_limit_usage(
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    budget = AiBudget(database_sessions)
    old_month = datetime(2027, 1, 1, 0, 59, 59, tzinfo=ZoneInfo("Europe/Belgrade"))
    old = await _reserve(budget, 100, now=old_month)
    await _reserve(budget, 100, now=_NEXT_MONTH)
    await budget.settle(old, input_tokens=100, output_tokens=20, actual_microusd=130)
    async with database_sessions() as session:
        recorded = await session.get(AiUsage, old.id)
        assert recorded is not None
        assert recorded.reserved_at == datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
        assert (recorded.maximum_microusd, recorded.actual_microusd) == (100, 130)
        assert (await monthly_ai_usage(session, old_month)).spent_microusd == 130
        assert (await monthly_ai_usage(session, _NEXT_MONTH)).reserved_microusd == 100


async def test_budget_migration_keeps_existing_jobs(postgres_schema: Settings) -> None:
    run_cli(postgres_schema, "alembic", "upgrade", "0057_installation_configuration")
    engine = create_engine(postgres_schema)
    try:
        sessions = create_sessions(engine)
        async with sessions.begin() as session:
            job = await enqueue(
                session,
                kind="system.database_probe",
                idempotency_key="before-ai-budget",
                payload={},
                now=_NOW,
            )
            postponed = await enqueue(
                session,
                kind="editorial.translate",
                idempotency_key="deferred-old-budget",
                payload={},
                now=_NOW,
                max_attempts=1,
            )
            other = await enqueue(
                session,
                kind="editorial.fact_check",
                idempotency_key="regular-retry",
                payload={},
                now=_NOW,
            )
            for kind, retry_at in (
                ("editorial.translate", _NEXT_MONTH),
                ("editorial.fact_check", _NEXT_MONTH.replace(day=2)),
            ):
                lease = await claim_next(
                    session, kinds=(kind,), lease_for=timedelta(minutes=1), now=_NOW
                )
                assert isinstance(lease, Lease)
                assert await fail(
                    session,
                    lease,
                    now=_NOW,
                    failure=Failure.HANDLER_ERROR,
                    retry_at=retry_at,
                )

        run_cli(postgres_schema, "alembic", "upgrade", "head")
        assert "No new upgrade operations detected." in run_cli(postgres_schema, "alembic", "check")
        budget = AiBudget(sessions)
        await _reserve(budget, 60)
        async with sessions() as session:
            unchanged = await session.get(Job, job.id)
            assert unchanged is not None and unchanged.state == JobState.QUEUED
            resumed = await session.get(Job, postponed.id)
            assert resumed is not None and resumed.state == JobState.QUEUED
            assert resumed.attempts == 1 and resumed.max_attempts == 2
            delayed = await session.get(Job, other.id)
            assert delayed is not None and delayed.available_at == _NEXT_MONTH.replace(day=2)
    finally:
        await engine.dispose()
