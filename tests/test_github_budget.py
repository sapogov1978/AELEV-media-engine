import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.source_adapters.contracts import SourceRateLimited
from aelev_media_engine.source_adapters.github.budget import (
    MAX_PUBLIC_GITHUB_REQUESTS_PER_HOUR,
    GitHubBudgetState,
    GitHubRequestBudget,
)

pytestmark = pytest.mark.postgres


async def _reserve(budget: GitHubRequestBudget) -> datetime | None:
    try:
        await budget.reserve()
    except SourceRateLimited as error:
        assert error.retry_at is not None
        return error.retry_at
    return None


async def test_concurrent_reservations_share_capacity_and_upstream_cooldown(
    database_sessions: async_sessionmaker[AsyncSession], migrated_schema: Settings
) -> None:
    second_engine = create_engine(migrated_schema)
    try:
        first = GitHubRequestBudget(database_sessions)
        second = GitHubRequestBudget(create_sessions(second_engine))
        start = asyncio.Event()

        async def attempt(budget: GitHubRequestBudget) -> datetime | None:
            await start.wait()
            return await _reserve(budget)

        concurrent = MAX_PUBLIC_GITHUB_REQUESTS_PER_HOUR + 10
        tasks = [
            asyncio.create_task(attempt(first if index % 2 == 0 else second))
            for index in range(concurrent)
        ]
        start.set()
        results = await asyncio.gather(*tasks)
        assert results.count(None) == MAX_PUBLIC_GITHUB_REQUESTS_PER_HOUR
        async with database_sessions.begin() as session:
            state = await session.get(GitHubBudgetState, 1)
            assert state is not None
            assert len(state.attempt_times) == MAX_PUBLIC_GITHUB_REQUESTS_PER_HOUR
            oldest = min(state.attempt_times)

        capacity_retry_at = oldest + timedelta(hours=1)
        assert {result for result in results if result is not None} == {capacity_retry_at}
        shorter_cooldown = oldest + timedelta(minutes=30)
        await first.defer_until(shorter_cooldown)
        assert await _reserve(second) == capacity_retry_at

        longer_cooldown = oldest + timedelta(hours=2)
        await asyncio.gather(
            second.defer_until(longer_cooldown),
            first.defer_until(shorter_cooldown),
        )
        await first.defer_until(shorter_cooldown)
    finally:
        await second_engine.dispose()

    restarted_engine = create_engine(migrated_schema)
    try:
        restarted = GitHubRequestBudget(create_sessions(restarted_engine))
        assert await _reserve(restarted) == longer_cooldown
    finally:
        await restarted_engine.dispose()


async def test_reservations_slide_and_expired_cooldown_is_cleared(
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    budget = GitHubRequestBudget(database_sessions)
    async with database_sessions.begin() as session:
        now = await session.scalar(select(func.clock_timestamp()))
    assert isinstance(now, datetime)
    await budget.defer_until(now - timedelta(minutes=1))

    recent = now - timedelta(minutes=30)
    async with database_sessions.begin() as session:
        state = await session.get(GitHubBudgetState, 1)
        assert state is not None
        state.attempt_times = [now - timedelta(hours=1)] + [recent] * (
            MAX_PUBLIC_GITHUB_REQUESTS_PER_HOUR - 1
        )

    await budget.reserve()
    assert await _reserve(budget) == recent + timedelta(hours=1)
    async with database_sessions.begin() as session:
        state = await session.get(GitHubBudgetState, 1)
        assert state is not None and state.blocked_until is None
        assert len(state.attempt_times) == MAX_PUBLIC_GITHUB_REQUESTS_PER_HOUR
        assert min(state.attempt_times) == recent
