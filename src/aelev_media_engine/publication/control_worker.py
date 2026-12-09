import asyncio
import logging
from collections.abc import Mapping, Set
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import Lease, as_utc, enqueue, lock_current_lease, utc_now
from aelev_media_engine.publication.control_route_models import ControlAttempt
from aelev_media_engine.publication.control_routes import (
    get_control_attempt,
    record_control_observation,
    reserve_control_attempt,
)
from aelev_media_engine.publication.control_transport import (
    ControlDeliveryAdapter,
    ControlObservation,
)
from aelev_media_engine.publication.delivery import require_delivery_active
from aelev_media_engine.publication.registry import PublicationConflict
from aelev_media_engine.security.access import AuthorizationError
from aelev_media_engine.worker import (
    DeferJob,
    Handler,
    InvalidJobPayload,
    JobHandler,
    LostLease,
    PreparedHandler,
    RetryJob,
    run_batch,
)

CONTROL_DELIVERY_KIND = "publication.control_delivery"
_RECONCILE_DELAY = timedelta(seconds=30)
logger = logging.getLogger(__name__)


async def _latest_control_job(session: AsyncSession, approval_id: UUID) -> Job | None:
    jobs = await session.scalars(
        select(Job)
        .where(
            Job.kind == CONTROL_DELIVERY_KIND,
            Job.payload["approval_id"].as_string() == str(approval_id),
        )
        .order_by(Job.created_at.desc(), Job.id.desc())
        .limit(1)
    )
    return jobs.one_or_none()


async def control_delivery_state(session: AsyncSession, approval_id: UUID) -> JobState | None:
    job = await _latest_control_job(session, approval_id)
    return None if job is None else job.state


async def enqueue_control_delivery(
    session: AsyncSession, approval_id: UUID, *, scheduled_at: datetime
) -> UUID:
    job = await enqueue(
        session,
        kind=CONTROL_DELIVERY_KIND,
        idempotency_key=str(approval_id),
        payload={"approval_id": str(approval_id)},
        now=utc_now(),
        available_at=scheduled_at,
        max_attempts=8,
    )
    return job.id


async def dispatch_control_now(
    sessions: async_sessionmaker[AsyncSession], job_id: UUID, approval_id: UUID, handler: JobHandler
) -> None:
    handlers = {CONTROL_DELIVERY_KIND: handler}
    try:
        result = await run_batch(sessions, handlers, job_ids=(job_id,), max_jobs=1)
        if not result.claimed:
            return
        async with sessions() as session:
            next_check = await session.scalar(
                select(Job.available_at).where(
                    Job.id == job_id,
                    Job.state == JobState.QUEUED,
                    select(ControlAttempt.id)
                    .where(
                        ControlAttempt.approval_id == approval_id,
                        ControlAttempt.state == "accepted",
                    )
                    .exists(),
                )
            )
        if next_check is None:
            return
        delay = (as_utc(next_check) - utc_now()).total_seconds()
        if delay <= _RECONCILE_DELAY.total_seconds():
            await asyncio.sleep(max(0, delay))
            await run_batch(sessions, handlers, job_ids=(job_id,), max_jobs=1)
    except (SQLAlchemyError, TimeoutError):
        logger.warning("Контрольный выпуск %s ожидает планового запуска", approval_id)


async def enqueue_control_reconciliation(
    session: AsyncSession,
    approval_id: UUID,
    *,
    adapter_keys: Set[str],
    without_lookup: Set[str] = frozenset(),
) -> None:
    root_job = await session.scalar(
        select(Job)
        .where(Job.kind == CONTROL_DELIVERY_KIND, Job.idempotency_key == str(approval_id))
        .with_for_update()
    )
    attempt = await get_control_attempt(session, approval_id)
    if root_job is None or attempt is None or attempt.state in {"absent", "published"}:
        raise PublicationConflict("Для контрольной отправки нет результата, ожидающего сверки")
    if attempt.adapter_key not in adapter_keys:
        raise PublicationConflict("Для сверки нужен подключённый адаптер")
    if attempt.adapter_key in without_lookup:
        raise PublicationConflict("Результат контрольной отправки сверяет редактор")
    current = await _latest_control_job(session, approval_id)
    if current is None or current.state in {JobState.QUEUED, JobState.RUNNING}:
        return
    await enqueue(
        session,
        kind=CONTROL_DELIVERY_KIND,
        idempotency_key=f"{approval_id}:reconcile:{current.id}",
        payload={"approval_id": str(approval_id)},
        now=utc_now(),
        max_attempts=8,
    )


def _approval_id(lease: Lease) -> UUID:
    value = lease.payload.get("approval_id")
    if set(lease.payload) != {"approval_id"} or not isinstance(value, str):
        raise InvalidJobPayload("Укажите согласование контрольной отправки")
    try:
        return UUID(value)
    except ValueError:
        raise InvalidJobPayload("Некорректное согласование контрольной отправки") from None


async def _noop(_session: AsyncSession, _lease: Lease) -> None:
    return None


def build_control_delivery_handler(
    adapters: Mapping[str, ControlDeliveryAdapter],
    *,
    without_lookup: Set[str] = frozenset(),
) -> PreparedHandler:
    async def prepare(sessions: async_sessionmaker[AsyncSession], lease: Lease) -> Handler:
        approval_id = _approval_id(lease)
        try:
            async with sessions.begin() as session:
                if not await lock_current_lease(session, lease, now=utc_now()):
                    raise LostLease
                operation = await get_control_attempt(session, approval_id)
                publish = operation is None
                if operation is None:
                    try:
                        await require_delivery_active(session)
                    except PublicationConflict:
                        raise DeferJob(utc_now() + _RECONCILE_DELAY) from None
                    operation = await reserve_control_attempt(session, approval_id, now=utc_now())
                if operation.state in {"published", "absent"}:
                    return _noop
                adapter = adapters.get(operation.adapter_key)
                if adapter is None:
                    raise DeferJob(utc_now() + _RECONCILE_DELAY)
                if not adapter.permits_target(operation.request):
                    raise InvalidJobPayload("Адаптер не подтверждает привязку аккаунта")
                lookup_supported = operation.adapter_key not in without_lookup
                if not publish and not lookup_supported and operation.state != "reserved":
                    return _noop
        except (AuthorizationError, PublicationConflict):
            raise InvalidJobPayload("Согласование контрольной отправки недоступно") from None

        request = operation.request
        async with sessions.begin() as session:
            if not await lock_current_lease(session, lease, now=utc_now()):
                raise LostLease
        remaining = (as_utc(lease.expires_at) - utc_now()).total_seconds()
        if remaining <= 0:
            raise LostLease
        unknown = ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="unknown",
        )
        observation = unknown
        if publish or lookup_supported:
            try:
                async with asyncio.timeout(min(20.0, remaining)):
                    observation = (
                        await adapter.publish(request)
                        if publish
                        else await adapter.lookup(request, operation.provider_reference)
                    )
            except (TimeoutError, OSError):
                pass
        if (
            not isinstance(observation, ControlObservation)
            or observation.attempt_id != request.attempt_id
            or observation.destination_url != request.destination_url
        ):
            if lookup_supported:
                raise RetryJob(utc_now() + _RECONCILE_DELAY)
            observation = unknown
        if (
            publish
            and observation.state in {"published", "absent"}
            and observation.rejection is None
        ):
            state = "accepted" if observation.state == "published" else "unknown"
            observation = observation.model_copy(
                update={"state": state, "provider_post_id": None, "published_at": None}
            )

        async with sessions.begin() as session:
            if not await lock_current_lease(session, lease, now=utc_now()):
                raise LostLease
            await record_control_observation(session, approval_id, observation, now=utc_now())
        if lookup_supported and observation.state in {"accepted", "unknown"}:
            raise RetryJob(observation.next_check_at(utc_now() + _RECONCILE_DELAY))
        return _noop

    return PreparedHandler(prepare)
