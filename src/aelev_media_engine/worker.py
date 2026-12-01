import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from math import isfinite

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.jobs import (
    ExhaustedJob,
    Failure,
    Lease,
    claim_next,
    fail,
    succeed,
    utc_now,
)

logger = logging.getLogger(__name__)

type Handler = Callable[[AsyncSession, Lease], Awaitable[None]]
type Clock = Callable[[], datetime]


class InvalidJobPayload(ValueError):
    """Постоянная ошибка данных задачи. Повтор не требуется."""


class LostLease(RuntimeError):
    """Попытка утратила право завершить задачу."""


class Outcome(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    LOST_LEASE = "lost_lease"


@dataclass
class BatchResult:
    claimed: int = 0
    succeeded: int = 0
    failed: int = 0
    exhausted: int = 0
    lost_lease: int = 0
    timed_out: bool = False


async def run_batch(
    sessions: async_sessionmaker[AsyncSession],
    handlers: Mapping[str, Handler],
    *,
    max_jobs: int = 20,
    max_seconds: float = 30,
    lease_for: timedelta = timedelta(seconds=60),
    clock: Clock = utc_now,
) -> BatchResult:
    """Обработать ограниченную порцию локальных транзакционных задач."""
    if max_jobs < 1 or not isfinite(max_seconds) or max_seconds <= 0:
        raise ValueError("Лимиты порции должны быть положительными")

    result = BatchResult()
    try:
        async with asyncio.timeout(max_seconds):
            for _ in range(max_jobs):
                async with sessions.begin() as session:
                    claimed = await claim_next(
                        session, now=clock(), lease_for=lease_for, kinds=tuple(handlers)
                    )
                if claimed is None:
                    break
                if isinstance(claimed, ExhaustedJob):
                    result.exhausted += 1
                    continue

                result.claimed += 1
                outcome = await _run_claim(sessions, handlers[claimed.kind], claimed, clock)
                match outcome:
                    case Outcome.SUCCEEDED:
                        result.succeeded += 1
                    case Outcome.FAILED:
                        result.failed += 1
                    case Outcome.LOST_LEASE:
                        result.lost_lease += 1
    except TimeoutError:
        result.timed_out = True

    return result


async def _run_claim(
    sessions: async_sessionmaker[AsyncSession],
    handler: Handler,
    lease: Lease,
    clock: Clock,
) -> Outcome:
    try:
        async with sessions.begin() as session:
            await handler(session, lease)
            if not await succeed(session, lease, now=clock()):
                raise LostLease
    except LostLease:
        return Outcome.LOST_LEASE
    except InvalidJobPayload:
        failure = Failure.INVALID_PAYLOAD
    except Exception as error:
        logger.warning("Ошибка обработки задачи %s (%s)", lease.job_id, type(error).__name__)
        failure = Failure.HANDLER_ERROR
    else:
        return Outcome.SUCCEEDED

    async with sessions.begin() as session:
        if not await fail(session, lease, now=clock(), failure=failure):
            return Outcome.LOST_LEASE
    return Outcome.FAILED
