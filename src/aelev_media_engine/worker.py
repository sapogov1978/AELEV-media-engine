import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from math import isfinite
from uuid import UUID

from sqlalchemy import ColumnElement
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import (
    ExhaustedJob,
    Failure,
    Lease,
    claim_next,
    fail,
    renew_lease,
    succeed,
    utc_now,
)

logger = logging.getLogger(__name__)

type Handler = Callable[[AsyncSession, Lease], Awaitable[None]]
type Clock = Callable[[], datetime]
type ScheduleDue = Callable[[AsyncSession, datetime, int], Awaitable[None]]
type Prepare = Callable[[async_sessionmaker[AsyncSession], Lease], Awaitable[Handler]]
type Checkpoint = Callable[[AsyncSession, BatchProgress | Lease], Awaitable[None]]


@dataclass(frozen=True)
class PreparedHandler:
    """Подготовить действие вне транзакции завершения задачи."""

    prepare: Prepare
    operation_seconds: float | None = None
    # Выбрать только задачи, которые можно прервать без нового внешнего действия.
    short_batch_filter: ColumnElement[bool] | None = None
    # Дождаться ответа на начатый запрос и продлевать аренду во время ожидания.
    wait_for_result: bool = False


type JobHandler = Handler | PreparedHandler


class InvalidJobPayload(ValueError):
    """Постоянная ошибка данных задачи. Повтор не требуется."""


class LostLease(RuntimeError):
    """Попытка утратила право завершить задачу."""


class RetryJob(RuntimeError):
    def __init__(self, retry_at: datetime, *, failure: Failure = Failure.HANDLER_ERROR) -> None:
        super().__init__("Поставщик отложил повтор задачи")
        self.retry_at = retry_at
        self.failure = failure


class DeferJob(RetryJob):
    """Отложить работу по условию допуска без расходования лимита попыток."""


class BatchProgress(StrEnum):
    STEP = "step"
    DRAINED = "drained"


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
    handlers: Mapping[str, JobHandler],
    *,
    max_jobs: int = 20,
    max_seconds: float = 30,
    lease_for: timedelta = timedelta(seconds=60),
    clock: Clock = utc_now,
    schedule_due: ScheduleDue | None = None,
    checkpoint: Checkpoint | None = None,
    background_kinds: frozenset[str] = frozenset(),
    job_ids: Collection[UUID] | None = None,
) -> BatchResult:
    """Обработать ограниченную порцию задач с транзакционным завершением."""
    if max_jobs < 1 or not isfinite(max_seconds) or max_seconds <= 0:
        raise ValueError("Лимиты порции должны быть положительными")

    result = BatchResult()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_seconds
    # Оставить время на допуск, запись ответа и завершение аренды.
    budgets = {
        kind: min(handler.operation_seconds, 0.7 * max_seconds, 0.7 * lease_for.total_seconds())
        for kind, handler in handlers.items()
        if isinstance(handler, PreparedHandler) and handler.operation_seconds is not None
    }
    try:
        async with asyncio.timeout_at(deadline) as batch_timer:
            if schedule_due is not None:
                async with sessions.begin() as session:
                    await schedule_due(session, clock(), max_jobs)
            for _ in range(max_jobs):
                remaining = deadline - loop.time()
                eligible = set(handlers)
                restrictions: list[ColumnElement[bool]] = []
                for kind, budget in budgets.items():
                    if remaining >= budget * 1.1:
                        continue
                    handler = handlers[kind]
                    if (
                        isinstance(handler, PreparedHandler)
                        and handler.short_batch_filter is not None
                        and remaining >= budget * 0.1
                    ):
                        restrictions.append((Job.kind != kind) | handler.short_batch_filter)
                    else:
                        eligible.remove(kind)
                async with sessions.begin() as session:
                    claimed = await claim_next(
                        session,
                        now=clock(),
                        lease_for=lease_for,
                        kinds=eligible,
                        background_kinds=background_kinds,
                        job_ids=job_ids,
                        job_filters=restrictions,
                    )
                    if checkpoint is not None:
                        if claimed is None:
                            await checkpoint(session, BatchProgress.DRAINED)
                        elif isinstance(claimed, ExhaustedJob):
                            await checkpoint(session, BatchProgress.STEP)
                        else:
                            await checkpoint(session, claimed)
                if claimed is None:
                    break
                if isinstance(claimed, ExhaustedJob):
                    result.exhausted += 1
                    continue

                if claimed.kind in budgets:
                    claimed = replace(
                        claimed, batch_deadline=deadline, operation_seconds=budgets[claimed.kind]
                    )
                result.claimed += 1
                handler = handlers[claimed.kind]
                wait = isinstance(handler, PreparedHandler) and handler.wait_for_result
                if wait:
                    batch_timer.reschedule(None)
                outcome = await _run_claim(
                    sessions, handler, claimed, clock, lease_for=lease_for, checkpoint=checkpoint
                )
                match outcome:
                    case Outcome.SUCCEEDED:
                        result.succeeded += 1
                    case Outcome.FAILED:
                        result.failed += 1
                    case Outcome.LOST_LEASE:
                        if checkpoint is not None:
                            async with sessions.begin() as session:
                                await checkpoint(session, BatchProgress.STEP)
                        result.lost_lease += 1
                if wait:
                    if loop.time() >= deadline:
                        if checkpoint is not None and result.claimed + result.exhausted < max_jobs:
                            async with sessions.begin() as session:
                                await checkpoint(session, BatchProgress.DRAINED)
                        break
                    batch_timer.reschedule(deadline)
    except TimeoutError:
        result.timed_out = True

    return result


async def _run_claim(
    sessions: async_sessionmaker[AsyncSession],
    handler: JobHandler,
    lease: Lease,
    clock: Clock,
    *,
    lease_for: timedelta,
    checkpoint: Checkpoint | None,
) -> Outcome:
    retry_at = None
    settling_progress = False
    try:
        if isinstance(handler, PreparedHandler) and handler.wait_for_result:
            pending = asyncio.ensure_future(handler.prepare(sessions, lease))
            try:
                while not pending.done():
                    done, _ = await asyncio.wait({pending}, timeout=lease_for.total_seconds() / 3)
                    if done:
                        break
                    settling_progress = True
                    async with sessions.begin() as session:
                        renewed = await renew_lease(
                            session, lease, now=clock(), lease_for=lease_for
                        )
                        if renewed is None:
                            raise LostLease
                        if checkpoint is not None:
                            await checkpoint(session, renewed)
                    lease = renewed
                    settling_progress = False
                apply = pending.result()
            finally:
                if not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
        elif isinstance(handler, PreparedHandler):
            apply = await handler.prepare(sessions, lease)
        else:
            apply = handler
        async with sessions.begin() as session:
            await apply(session, lease)
            if not await succeed(session, lease, now=clock()):
                raise LostLease
            if checkpoint is not None:
                settling_progress = True
                await checkpoint(session, BatchProgress.STEP)
    except LostLease:
        return Outcome.LOST_LEASE
    except InvalidJobPayload:
        failure = Failure.INVALID_PAYLOAD
    except DeferJob as error:
        failure = Failure.DEFERRED
        retry_at = error.retry_at
    except RetryJob as error:
        failure = error.failure
        retry_at = error.retry_at
    except Exception as error:
        if settling_progress:
            # Сбой при записи исхода или подтверждении commit должен восстановить саму порцию.
            raise
        logger.warning("Ошибка обработки задачи %s (%s)", lease.job_id, type(error).__name__)
        failure = Failure.HANDLER_ERROR
    else:
        return Outcome.SUCCEEDED

    async with sessions.begin() as session:
        if not await fail(session, lease, now=clock(), failure=failure, retry_at=retry_at):
            return Outcome.LOST_LEASE
        if checkpoint is not None:
            await checkpoint(session, BatchProgress.STEP)
    return Outcome.FAILED
