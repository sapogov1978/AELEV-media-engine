from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, case, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.job_models import AttemptState, Job, JobAttempt, JobPayload, JobState


class IdempotencyConflict(ValueError):
    """Один ключ задачи использован для разных данных."""


class Failure(StrEnum):
    HANDLER_ERROR = "handler_error"
    FEED_HTML = "feed_html"
    FEED_XML = "feed_xml"
    INVALID_PAYLOAD = "invalid_payload"
    LEASE_EXPIRED = "lease_expired"
    DEFERRED = "deferred"


@dataclass(frozen=True)
class EnqueuedJob:
    id: UUID
    created: bool


@dataclass(frozen=True)
class Lease:
    job_id: UUID
    kind: str
    payload: JobPayload
    token: UUID
    expires_at: datetime
    # Эти поля действуют только внутри текущего запуска обработчика.
    batch_deadline: float | None = None
    operation_seconds: float | None = None


@dataclass(frozen=True)
class ExhaustedJob:
    job_id: UUID


def utc_now() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("Временная отметка задачи должна содержать часовой пояс")
    return value.astimezone(UTC)


def retry_delay(attempt_number: int) -> timedelta:
    return timedelta(seconds=min(2 ** min(attempt_number - 1, 9), 300))


async def enqueue(
    session: AsyncSession,
    *,
    kind: str,
    idempotency_key: str,
    payload: JobPayload,
    now: datetime,
    available_at: datetime | None = None,
    max_attempts: int = 3,
) -> EnqueuedJob:
    """Добавить задачу в транзакции вызывающего сервиса."""
    now = as_utc(now)
    statement = (
        insert(Job)
        .values(
            id=uuid4(),
            kind=kind,
            idempotency_key=idempotency_key,
            payload=payload,
            state=JobState.QUEUED,
            available_at=as_utc(available_at) if available_at is not None else now,
            max_attempts=max_attempts,
            attempts=0,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(constraint="uq_jobs_kind_idempotency")
        .returning(Job.id)
    )
    new_id = await session.scalar(statement)
    if new_id is not None:
        return EnqueuedJob(new_id, created=True)

    existing = (
        await session.execute(
            select(Job.id, (Job.payload == payload).label("same_payload")).where(
                Job.kind == kind, Job.idempotency_key == idempotency_key
            )
        )
    ).one()
    if not existing.same_payload:
        raise IdempotencyConflict("У этой задачи уже есть другие данные")
    return EnqueuedJob(existing.id, created=False)


async def claim_next(
    session: AsyncSession,
    *,
    now: datetime,
    lease_for: timedelta,
    kinds: Collection[str],
    background_kinds: Collection[str] = (),
    job_ids: Collection[UUID] | None = None,
    job_filters: Collection[ColumnElement[bool]] = (),
) -> Lease | ExhaustedJob | None:
    """Захватить одну задачу или завершить последнюю истёкшую попытку."""
    now = as_utc(now)
    if lease_for <= timedelta(0):
        raise ValueError("Аренда должна иметь положительный срок")
    ready = (Job.state == JobState.QUEUED) & (Job.available_at <= now)
    expired = (Job.state == JobState.RUNNING) & (Job.lease_expires_at <= now)
    priority = case((Job.kind.in_(background_kinds), 1), else_=0)
    statement = select(Job).where(Job.kind.in_(kinds), ready | expired, *job_filters)
    if job_ids is not None:
        statement = statement.where(Job.id.in_(job_ids))
    job = await session.scalar(
        # В пределах приоритета сначала восстанавливаем прерванные попытки.
        # У ожидающих задач срок аренды всегда NULL (ck_jobs_lease_state).
        statement.order_by(
            priority, Job.lease_expires_at.asc().nulls_last(), Job.available_at, Job.id
        )
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if job is None:
        return None

    if job.state == JobState.RUNNING:
        await _finish_attempt(session, job, now, AttemptState.EXPIRED, Failure.LEASE_EXPIRED)

    job.updated_at = now
    if job.attempts >= job.max_attempts:
        _clear_lease(job, JobState.DEAD_LETTER)
        return ExhaustedJob(job.id)

    job.attempts += 1
    job.state = JobState.RUNNING
    token = uuid4()
    expires_at = now + lease_for
    job.lease_token = token
    job.lease_expires_at = expires_at
    session.add(
        JobAttempt(
            job_id=job.id,
            number=job.attempts,
            lease_token=token,
            state=AttemptState.RUNNING,
            started_at=now,
            lease_expires_at=expires_at,
        )
    )
    return Lease(job.id, job.kind, job.payload, token, expires_at)


async def renew_lease(
    session: AsyncSession, lease: Lease, *, now: datetime, lease_for: timedelta
) -> Lease | None:
    """Продлить только действующую попытку с прежним маркером владельца."""
    now = as_utc(now)
    if lease_for <= timedelta(0):
        raise ValueError("Аренда должна иметь положительный срок")
    job = await _find_leased_job(session, lease, now)
    if job is None:
        return None
    attempt = await session.get(JobAttempt, (job.id, job.attempts))
    if (
        attempt is None
        or attempt.lease_token != lease.token
        or attempt.state != AttemptState.RUNNING
    ):
        raise RuntimeError("Не найдена активная попытка задачи")
    expires_at = max(lease.expires_at, now + lease_for)
    job.updated_at = now
    job.lease_expires_at = attempt.lease_expires_at = expires_at
    return replace(lease, expires_at=expires_at)


async def succeed(session: AsyncSession, lease: Lease, *, now: datetime) -> bool:
    now = as_utc(now)
    job = await _find_leased_job(session, lease, now)
    if job is None:
        return False

    await _finish_attempt(session, job, now, AttemptState.SUCCEEDED)
    job.updated_at = now
    _clear_lease(job, JobState.SUCCEEDED)
    return True


async def lock_current_lease(session: AsyncSession, lease: Lease, *, now: datetime) -> bool:
    """Проверить аренду и удерживать строку задачи до конца транзакции."""
    return await _find_leased_job(session, lease, as_utc(now)) is not None


async def fail(
    session: AsyncSession,
    lease: Lease,
    *,
    now: datetime,
    failure: Failure,
    retry_at: datetime | None = None,
) -> bool:
    now = as_utc(now)
    job = await _find_leased_job(session, lease, now)
    if job is None:
        return False

    if failure is Failure.DEFERRED and job.max_attempts < 2_147_483_647:
        # История захватов остаётся последовательной, а отложенная работа не тратит лимит.
        job.max_attempts += 1
    can_retry = job.attempts < job.max_attempts and failure in {
        Failure.HANDLER_ERROR,
        Failure.DEFERRED,
        Failure.FEED_HTML,
        Failure.FEED_XML,
    }
    attempt_state = AttemptState.RETRY if can_retry else AttemptState.DEAD_LETTER
    await _finish_attempt(session, job, now, attempt_state, failure)
    job.updated_at = now
    if can_retry:
        job.available_at = now + retry_delay(job.attempts)
        _clear_lease(job, JobState.QUEUED)
    else:
        _clear_lease(job, JobState.DEAD_LETTER)
    if retry_at is not None:
        job.available_at = max(job.available_at, as_utc(retry_at))
    return True


async def _find_leased_job(session: AsyncSession, lease: Lease, now: datetime) -> Job | None:
    statement = (
        select(Job)
        .where(
            Job.id == lease.job_id,
            Job.state == JobState.RUNNING,
            Job.lease_token == lease.token,
            Job.lease_expires_at > now,
        )
        .with_for_update()
    )
    return (await session.scalars(statement)).one_or_none()


async def _finish_attempt(
    session: AsyncSession,
    job: Job,
    now: datetime,
    state: AttemptState,
    failure: Failure | None = None,
) -> None:
    attempt = await session.get(JobAttempt, (job.id, job.attempts))
    if attempt is None or attempt.lease_token != job.lease_token:
        raise RuntimeError("Не найдена активная попытка задачи")
    attempt.state = state
    attempt.finished_at = now
    attempt.error_code = failure.value if failure is not None else None


def _clear_lease(job: Job, new_state: JobState) -> None:
    job.state = new_state
    job.lease_token = None
    job.lease_expires_at = None
