import asyncio
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from conftest import run_cli
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.ai.budget import (
    AiBudget,
    AiUsage,
    AiUsageState,
    BudgetExceeded,
    BudgetReservation,
    BudgetSettlementConflict,
)
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import enqueue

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


async def test_uses_total_and_task_limits_and_settles_idempotently(
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    budget = AiBudget(
        database_sessions,
        monthly_limit_microusd=100,
        task_limits_microusd={"translation": 50, "disabled": 0},
    )
    with pytest.raises(BudgetExceeded) as disabled:
        await _reserve(budget, 1, task="disabled")
    assert disabled.value.retry_at == _NEXT_MONTH
    first = await _reserve(budget, 40)
    with pytest.raises(BudgetExceeded) as task_exhausted:
        await _reserve(budget, 11)
    assert task_exhausted.value.retry_at == _NEXT_MONTH

    await budget.settle(first, input_tokens=70, output_tokens=18, actual_microusd=30)
    await budget.settle(first, input_tokens=70, output_tokens=18, actual_microusd=30)
    with pytest.raises(BudgetSettlementConflict):
        await budget.settle(first, input_tokens=70, output_tokens=19, actual_microusd=30)
    with pytest.raises(BudgetSettlementConflict):
        await budget.cancel_unbilled(first)
    second = await _reserve(budget, 20)
    unbilled = await _reserve(budget, 50, task="fact_check")
    with pytest.raises(BudgetExceeded):
        await _reserve(budget, 1, task="fact_check")
    await budget.cancel_unbilled(unbilled)
    await budget.cancel_unbilled(unbilled)
    with pytest.raises(BudgetSettlementConflict):
        await budget.settle(unbilled, input_tokens=0, output_tokens=0, actual_microusd=0)
    await _reserve(budget, 50, task="fact_check")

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
        assert await session.scalar(select(func.count()).select_from(AiUsage)) == 4


async def test_concurrent_workers_and_restarted_worker_share_reserved_budget(
    database_sessions: async_sessionmaker[AsyncSession], migrated_schema: Settings
) -> None:
    first = AiBudget(database_sessions, monthly_limit_microusd=100)
    second_engine = create_engine(migrated_schema)
    try:
        second = AiBudget(create_sessions(second_engine), monthly_limit_microusd=100)
        start = asyncio.Event()

        async def attempt(budget: AiBudget) -> bool:
            await start.wait()
            try:
                await _reserve(budget, 20)
            except BudgetExceeded as exc:
                assert exc.retry_at == _NEXT_MONTH
                return False
            return True

        tasks = [
            asyncio.create_task(attempt(first if index % 2 == 0 else second)) for index in range(12)
        ]
        start.set()
        assert sum(await asyncio.gather(*tasks)) == 5
    finally:
        await second_engine.dispose()

    restarted_engine = create_engine(migrated_schema)
    try:
        restarted = AiBudget(create_sessions(restarted_engine), monthly_limit_microusd=100)
        with pytest.raises(BudgetExceeded):
            await _reserve(restarted, 1)
    finally:
        await restarted_engine.dispose()


async def test_utc_month_resets_and_preserves_late_and_over_limit_usage(
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    budget = AiBudget(database_sessions, monthly_limit_microusd=100)
    old_month = datetime(2027, 1, 1, 0, 59, 59, tzinfo=ZoneInfo("Europe/Belgrade"))
    old = await _reserve(budget, 100, now=old_month)
    with pytest.raises(BudgetExceeded) as exhausted:
        await _reserve(budget, 1, now=old_month)
    assert exhausted.value.retry_at == _NEXT_MONTH
    await _reserve(budget, 100, now=_NEXT_MONTH)
    await budget.settle(old, input_tokens=100, output_tokens=20, actual_microusd=130)
    with pytest.raises(BudgetExceeded):
        await _reserve(budget, 1, now=old_month)
    async with database_sessions() as session:
        recorded = await session.get(AiUsage, old.id)
        assert recorded is not None
        assert recorded.reserved_at == datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
        assert (recorded.maximum_microusd, recorded.actual_microusd) == (100, 130)
    await _reserve(budget, 100, now=datetime(2027, 2, 1, tzinfo=UTC))


async def test_budget_migration_keeps_existing_jobs(postgres_schema: Settings) -> None:
    run_cli(postgres_schema, "alembic", "upgrade", "0012_telegram_protected_content")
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

        run_cli(postgres_schema, "alembic", "upgrade", "head")
        assert "No new upgrade operations detected." in run_cli(postgres_schema, "alembic", "check")
        budget = AiBudget(sessions, monthly_limit_microusd=100)
        await _reserve(budget, 60)
        async with sessions() as session:
            unchanged = await session.get(Job, job.id)
            assert unchanged is not None and unchanged.state == JobState.QUEUED
    finally:
        await engine.dispose()
