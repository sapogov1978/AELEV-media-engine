import asyncio
from collections.abc import AsyncIterator, Mapping, Set
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Protocol, cast
from uuid import UUID, uuid4

from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy import ColumnElement, String, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import Lease, as_utc, enqueue, lock_current_lease, utc_now
from aelev_media_engine.publication.automatic_models import (
    OCCUPIED_AUTOMATIC_STATES,
    AutomaticAttemptState,
    AutomaticDeliveryAttempt,
    AutomaticDeliveryIntent,
    AutomaticDeliveryObservation,
)
from aelev_media_engine.publication.automatic_transport import (
    AutomaticDeliveryAdapter,
    AutomaticDeliveryAdmission,
    AutomaticDeliveryRequest,
    PublicationURLVerifier,
    editor_confirms_delivery,
)
from aelev_media_engine.publication.control_transport import (
    ControlObservation,
    ControlRejection,
)
from aelev_media_engine.publication.delivery import require_delivery_active
from aelev_media_engine.publication.registry import (
    ApprovalReplaced,
    ChannelExcluded,
    PublicationConflict,
    PublicationDeferred,
)
from aelev_media_engine.publication.schemas import AccountURL
from aelev_media_engine.security.access import AuthorizationError, record_audit
from aelev_media_engine.worker import (
    DeferJob,
    Handler,
    InvalidJobPayload,
    LostLease,
    PreparedHandler,
    RetryJob,
)

AUTOMATIC_DELIVERY_KIND = "publication.automatic_delivery"
_RECONCILE_DELAY = timedelta(seconds=30)
_MAX_ATTEMPTS = 8
_OPERATION_SECONDS = 20.0
_REQUEST = TypeAdapter(AutomaticDeliveryRequest)
_PUBLICATION_URL = TypeAdapter(cast(type[str], AccountURL))
_UNFINISHED = {JobState.QUEUED, JobState.RUNNING}


class _DeliveryCancelled(RuntimeError):
    pass


class _Admission(Protocol):
    async def __call__(
        self,
        session: AsyncSession,
        intent: AutomaticDeliveryIntent,
        /,
        *,
        attempt_id: UUID,
        now: datetime,
        automatic_adapter_keys: Set[str],
    ) -> AutomaticDeliveryAdmission: ...


class AutomaticDeliveryStatus(BaseModel):
    intent_id: UUID
    job_state: JobState | None
    attempt_id: UUID | None
    attempt_state: AutomaticAttemptState | None
    rejection: ControlRejection | None = None
    provider_reference: str | None
    send_number: int | None
    cancelled_at: datetime | None


def _job_scope(intent_id: UUID) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    return (
        Job.kind == AUTOMATIC_DELIVERY_KIND,
        Job.payload["intent_id"].as_string() == str(intent_id),
    )


async def _latest_job(
    session: AsyncSession, intent_id: UUID, *, evidence: bool | None = None
) -> Job | None:
    query = (
        select(Job)
        .where(*_job_scope(intent_id))
        .order_by(Job.created_at.desc(), Job.id.desc())
        .limit(1)
    )
    if evidence is not None:
        url = Job.payload["publication_url"].as_string()
        query = query.where(url.is_not(None) if evidence else url.is_(None))
    jobs = await session.scalars(query)
    return jobs.one_or_none()


async def _attempt(session: AsyncSession, intent_id: UUID) -> AutomaticDeliveryAttempt | None:
    rows = await session.scalars(
        select(AutomaticDeliveryAttempt)
        .where(AutomaticDeliveryAttempt.intent_id == intent_id)
        .execution_options(populate_existing=True)
    )
    return rows.one_or_none()


async def _intent(
    session: AsyncSession, intent_id: UUID, *, lock: bool = False
) -> AutomaticDeliveryIntent:
    if lock:
        intent = await session.scalar(
            select(AutomaticDeliveryIntent)
            .where(AutomaticDeliveryIntent.id == intent_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    else:
        intent = await session.get(AutomaticDeliveryIntent, intent_id)
    if intent is None:
        raise PublicationConflict("Автоматическая отправка не найдена")
    return intent


async def get_automatic_delivery_status(
    session: AsyncSession, intent_id: UUID
) -> AutomaticDeliveryStatus:
    intent = await _intent(session, intent_id)
    job = await _latest_job(session, intent_id)
    attempt = await _attempt(session, intent_id)
    return AutomaticDeliveryStatus(
        intent_id=intent_id,
        job_state=None if job is None else job.state,
        attempt_id=None if attempt is None else attempt.id,
        attempt_state=None if attempt is None else attempt.state,
        rejection=None if attempt is None else attempt.rejection,
        provider_reference=None if attempt is None else attempt.provider_reference,
        send_number=None if attempt is None else attempt.send_number,
        cancelled_at=intent.cancelled_at,
    )


async def cancel_automatic_delivery(
    session: AsyncSession, intent_id: UUID, *, actor_id: UUID | None = None
) -> None:
    intent = await _intent(session, intent_id, lock=True)
    if intent.cancelled_at is not None:
        return
    if await _attempt(session, intent_id) is not None:
        raise PublicationConflict("Автоматическая отправка уже началась и требует сверки")
    intent.cancelled_at = utc_now()
    record_audit(
        session,
        actor_id=actor_id,
        subject_id=intent.id,
        action="publication.automatic_cancelled",
        now=intent.cancelled_at,
    )


async def enqueue_automatic_delivery(
    session: AsyncSession,
    intent_id: UUID,
    *,
    scheduled_at: datetime | None,
    route_id: UUID | None = None,
    requeued_at: datetime | None = None,
) -> None:
    key = str(intent_id) if route_id is None else f"{intent_id}:route:{route_id}"
    if requeued_at is not None:
        pending = select(Job.id).where(
            *_job_scope(intent_id),
            Job.payload["publication_url"].as_string().is_(None),
            Job.state.in_(_UNFINISHED),
        )
        if await session.scalar(select(pending.exists())):
            return
        key = f"{key}:requeue:{as_utc(requeued_at).isoformat()}"
    await enqueue(
        session,
        kind=AUTOMATIC_DELIVERY_KIND,
        idempotency_key=key,
        payload={"intent_id": str(intent_id)},
        now=utc_now(),
        available_at=scheduled_at,
        max_attempts=_MAX_ATTEMPTS,
    )


async def enqueue_automatic_reconciliation(
    session: AsyncSession,
    intent_id: UUID,
    *,
    adapter_keys: frozenset[str],
    publication_url: str | None = None,
    actor_id: UUID | None = None,
    evidence_adapter_keys: frozenset[str] = frozenset(),
) -> None:
    root_job = await session.scalar(
        select(Job)
        .where(Job.kind == AUTOMATIC_DELIVERY_KIND, Job.idempotency_key == str(intent_id))
        .with_for_update()
    )
    attempt = await _attempt(session, intent_id)
    if root_job is None or attempt is None or attempt.state == "published":
        raise PublicationConflict("Нет автоматической отправки, ожидающей сверки")
    if attempt.adapter_key not in adapter_keys:
        raise PublicationConflict("Для сверки нужен подключённый адаптер")
    if publication_url is not None:
        if attempt.state != "unknown" or attempt.provider_reference is not None:
            raise PublicationConflict(
                "Ссылку можно указать при неизвестном результате без ID поста"
            )
        if attempt.adapter_key not in evidence_adapter_keys:
            raise PublicationConflict("Адаптер не поддерживает сверку по ссылке на пост")
        await _enqueue_evidence(session, attempt, publication_url, actor_id)
        return
    current = await _latest_job(session, intent_id, evidence=False)
    if current is None or current.state in _UNFINISHED:
        return
    await enqueue(
        session,
        kind=AUTOMATIC_DELIVERY_KIND,
        idempotency_key=f"{intent_id}:reconcile:{current.id}",
        payload={"intent_id": str(intent_id)},
        now=utc_now(),
        max_attempts=_MAX_ATTEMPTS,
    )


async def _enqueue_evidence(
    session: AsyncSession,
    attempt: AutomaticDeliveryAttempt,
    publication_url: str,
    actor_id: UUID | None,
) -> None:
    try:
        publication_url = _PUBLICATION_URL.validate_python(publication_url)
    except ValidationError:
        raise PublicationConflict("Укажите HTTPS-ссылку на опубликованный пост") from None
    current = await _latest_job(session, attempt.intent_id, evidence=True)
    if current is not None and current.state in _UNFINISHED:
        if current.payload["publication_url"] != publication_url:
            raise PublicationConflict("Дождитесь результата проверки предыдущей ссылки")
        return
    now = utc_now()
    await enqueue(
        session,
        kind=AUTOMATIC_DELIVERY_KIND,
        idempotency_key=f"{attempt.intent_id}:evidence:{uuid4()}",
        payload={"intent_id": str(attempt.intent_id), "publication_url": publication_url},
        now=now,
        max_attempts=_MAX_ATTEMPTS,
    )
    record_audit(
        session,
        actor_id=actor_id,
        subject_id=attempt.id,
        action="publication.automatic_evidence_submitted",
        now=now,
    )


def _intent_id(lease: Lease) -> UUID:
    value = lease.payload.get("intent_id")
    if set(lease.payload) - {"intent_id", "publication_url"} or not isinstance(value, str):
        raise InvalidJobPayload("Укажите идентификатор автоматической отправки")
    try:
        return UUID(value)
    except ValueError:
        raise InvalidJobPayload("Некорректный идентификатор автоматической отправки") from None


def _intent_binding(intent: AutomaticDeliveryIntent) -> tuple[UUID, UUID, UUID, UUID, str]:
    return (
        intent.draft_id,
        intent.approval_id,
        intent.destination_id,
        intent.route_id,
        intent.destination_url,
    )


def _version(attempt: AutomaticDeliveryAttempt | None) -> tuple[UUID, int, str] | None:
    return None if attempt is None else (attempt.id, attempt.send_number, attempt.state)


def _matches_intent(
    request: AutomaticDeliveryRequest, intent: AutomaticDeliveryIntent, attempt_id: UUID
) -> bool:
    return (
        request.attempt_id == attempt_id
        and request.route_id == intent.route_id
        and request.destination_id == intent.destination_id
        and request.destination_url == intent.destination_url
    )


def _stored_request(
    intent: AutomaticDeliveryIntent, attempt: AutomaticDeliveryAttempt
) -> AutomaticDeliveryRequest:
    try:
        request = _REQUEST.validate_python(attempt.request_snapshot)
    except ValidationError:
        raise InvalidJobPayload("Сохранённый материал автоматической отправки повреждён") from None
    if not _matches_intent(request, intent, attempt.id):
        raise InvalidJobPayload("Сохранённое назначение автоматической отправки изменилось")
    return request


def _adapter(
    adapters: Mapping[str, AutomaticDeliveryAdapter],
    key: str,
    request: AutomaticDeliveryRequest,
    *,
    publish: bool,
) -> AutomaticDeliveryAdapter:
    adapter = adapters.get(key)
    if adapter is None:
        raise DeferJob(utc_now() + _RECONCILE_DELAY)
    if not adapter.permits_target(request):
        raise InvalidJobPayload("Адаптер не подтверждает привязку аккаунта")
    if publish and not adapter.supports_content(request):
        raise InvalidJobPayload("Адаптер не поддерживает согласованный формат публикации")
    return adapter


async def _reserve(
    session: AsyncSession,
    intent: AutomaticDeliveryIntent,
    previous: AutomaticDeliveryAttempt | None,
    adapters: Mapping[str, AutomaticDeliveryAdapter],
    admit: _Admission,
) -> tuple[AutomaticDeliveryAttempt, AutomaticDeliveryRequest, AutomaticDeliveryAdapter]:
    try:
        await require_delivery_active(session)
    except PublicationConflict:
        raise DeferJob(utc_now() + _RECONCILE_DELAY) from None
    binding = _intent_binding(intent)
    version = _version(previous)
    attempt_id = uuid4() if previous is None else previous.id
    resolved = await admit(
        session,
        intent,
        now=utc_now(),
        attempt_id=attempt_id,
        automatic_adapter_keys=frozenset(adapters),
    )
    # Допуск уже блокирует черновик. Берём строку намерения после черновика,
    # как при сохранении расписания.
    intent = await _intent(session, intent.id, lock=True)
    if intent.cancelled_at is not None:
        raise _DeliveryCancelled
    attempt = await _attempt(session, intent.id)
    if binding != _intent_binding(intent) or version != _version(attempt):
        raise RetryJob(utc_now() + _RECONCILE_DELAY)
    request = resolved.request
    if not _matches_intent(request, intent, attempt_id):
        raise InvalidJobPayload("Допуск относится к другому назначению")
    if attempt is not None and (
        attempt.adapter_key != resolved.adapter_key or _stored_request(intent, attempt) != request
    ):
        raise InvalidJobPayload("Согласованный материал прежней попытки изменился")
    adapter = _adapter(adapters, resolved.adapter_key, request, publish=True)
    destination_digest = sha256(intent.destination_url.encode()).digest()
    occupied = await session.scalar(
        select(AutomaticDeliveryAttempt.id).where(
            AutomaticDeliveryAttempt.draft_id == intent.draft_id,
            AutomaticDeliveryAttempt.destination_url_digest == destination_digest,
            AutomaticDeliveryAttempt.destination_url == intent.destination_url,
            AutomaticDeliveryAttempt.intent_id != intent.id,
            AutomaticDeliveryAttempt.state.in_(OCCUPIED_AUTOMATIC_STATES),
        )
    )
    if occupied is not None:
        raise PublicationConflict("Для публикации и аккаунта уже есть автоматическая попытка")
    now = utc_now()
    if attempt is None:
        attempt = AutomaticDeliveryAttempt(
            id=attempt_id,
            intent_id=intent.id,
            draft_id=intent.draft_id,
            destination_id=intent.destination_id,
            destination_url=intent.destination_url,
            destination_url_digest=destination_digest,
            adapter_key=resolved.adapter_key,
            request_snapshot=cast(dict[str, object], _REQUEST.dump_python(request, mode="json")),
            state="reserved",
            send_number=1,
            reserved_at=now,
        )
        session.add(attempt)
        action = "publication.automatic_reserved"
    else:
        attempt.send_number += 1
        attempt.reserved_at = now
        attempt.state = "reserved"
        attempt.rejection = None
        attempt.retry_not_before = None
        attempt.provider_reference = None
        action = "publication.automatic_resubmitted"
    record_audit(session, actor_id=None, subject_id=attempt.id, action=action, now=now)
    return attempt, request, adapter


async def _observe(
    session: AsyncSession,
    intent_id: UUID,
    expected: tuple[UUID, int, str],
    observation: ControlObservation,
    *,
    actor_id: UUID | None = None,
) -> None:
    await _intent(session, intent_id, lock=True)
    attempt = await _attempt(session, intent_id)
    if attempt is None or _version(attempt) != expected:
        raise RetryJob(utc_now() + _RECONCILE_DELAY)
    if (
        attempt.provider_reference is not None
        and observation.provider_reference is not None
        and attempt.provider_reference != observation.provider_reference
    ):
        raise RetryJob(utc_now() + _RECONCILE_DELAY)
    if observation.provider_post_id is not None:
        other = await session.scalar(
            select(AutomaticDeliveryAttempt.id).where(
                AutomaticDeliveryAttempt.id != attempt.id,
                AutomaticDeliveryAttempt.destination_url_digest == attempt.destination_url_digest,
                AutomaticDeliveryAttempt.adapter_key == attempt.adapter_key,
                AutomaticDeliveryAttempt.provider_post_id == observation.provider_post_id,
            )
        )
        if other is not None:
            raise InvalidJobPayload("Этот пост уже подтверждает другую автоматическую отправку")
    now = utc_now()
    session.add(
        AutomaticDeliveryObservation(
            id=uuid4(),
            attempt_id=attempt.id,
            send_number=attempt.send_number,
            state=observation.state,
            rejection=observation.rejection,
            provider_reference=observation.provider_reference,
            observed_at=now,
            published_at=observation.published_at
            if observation.published_at is not None and observation.published_at <= now
            else None,
        )
    )
    attempt.retry_not_before = observation.retry_at if observation.rejection else None
    attempt.state = observation.state
    attempt.rejection = observation.rejection
    attempt.provider_reference = observation.provider_reference or attempt.provider_reference
    attempt.provider_post_id = observation.provider_post_id
    record_audit(
        session,
        actor_id=actor_id,
        subject_id=attempt.id,
        action="publication.automatic_confirmed_by_editor"
        if actor_id is not None
        else f"publication.automatic_{observation.state}",
        now=now,
    )


async def record_editor_confirmation(
    session: AsyncSession,
    intent_id: UUID,
    *,
    attempt_id: UUID,
    send_number: int,
    adapters: Mapping[str, AutomaticDeliveryAdapter],
    actor_id: UUID,
) -> None:
    intent = await _intent(session, intent_id, lock=True)
    attempt = await _attempt(session, intent_id)
    if (
        intent.cancelled_at is not None
        or attempt is None
        or attempt.id != attempt_id
        or attempt.send_number != send_number
    ):
        raise PublicationConflict("Отправка изменилась. Обновите список отправок.")
    adapter = adapters.get(attempt.adapter_key)
    if adapter is None or not editor_confirms_delivery(adapter):
        raise PublicationConflict("Адаптер не поддерживает подтверждение редактором")
    if attempt.state == "published":
        return
    if attempt.state not in {"accepted", "unknown"}:
        raise PublicationConflict("Отправка не ожидает подтверждения редактора")
    try:
        request = _stored_request(intent, attempt)
    except InvalidJobPayload as error:
        raise PublicationConflict(str(error)) from None
    if not adapter.permits_target(request):
        raise PublicationConflict("Проверьте привязку аккаунта для этой отправки")
    await _observe(
        session,
        intent.id,
        (attempt.id, send_number, attempt.state),
        ControlObservation(
            attempt_id=attempt.id,
            destination_url=intent.destination_url,
            state="published",
            provider_reference=attempt.provider_reference or f"editor:{attempt.id}:{send_number}",
        ),
        actor_id=actor_id,
    )
    await session.flush()


async def _noop(_session: AsyncSession, _lease: Lease) -> None:
    return None


async def _finish_excluded_channel(session: AsyncSession, lease: Lease) -> None:
    if not await lock_current_lease(session, lease, now=utc_now()):
        raise LostLease
    intent = await _intent(session, _intent_id(lease))
    excluded = await session.scalar(
        select(Draft.excluded_development_channels)
        .where(Draft.id == intent.draft_id)
        .with_for_update()
    )
    # Редактор мог вернуть канал в очередь между проверкой допуска и завершением задачи.
    if excluded is not None and intent.destination_id not in excluded:
        raise DeferJob(utc_now())


@asynccontextmanager
async def _operation_timeout(lease: Lease, *, publish: bool = False) -> AsyncIterator[None]:
    remaining = (as_utc(lease.expires_at) - utc_now()).total_seconds()
    if remaining <= 0:
        raise LostLease
    budget = min(lease.operation_seconds or _OPERATION_SECONDS, remaining)
    seconds = budget
    if not publish and lease.batch_deadline is not None:
        # Оставить время на запись результата сверки и завершение аренды.
        seconds = min(budget, 0.9 * (lease.batch_deadline - asyncio.get_running_loop().time()))
        if seconds <= 0:
            raise DeferJob(utc_now() + _RECONCILE_DELAY)
    timer = asyncio.timeout(seconds)
    try:
        async with timer:
            yield
    except TimeoutError:
        if seconds < budget and timer.expired():
            # Конец порции не расходует попытку и не меняет ответ площадки.
            raise DeferJob(utc_now() + _RECONCILE_DELAY) from None
        raise


async def _verify_evidence(
    sessions: async_sessionmaker[AsyncSession],
    lease: Lease,
    intent_id: UUID,
    adapters: Mapping[str, AutomaticDeliveryAdapter],
) -> Handler:
    try:
        url = _PUBLICATION_URL.validate_python(lease.payload["publication_url"])
    except ValidationError:
        raise InvalidJobPayload("Укажите HTTPS-ссылку на опубликованный пост") from None
    async with sessions.begin() as session:
        if not await lock_current_lease(session, lease, now=utc_now()):
            raise LostLease
        intent = await _intent(session, intent_id, lock=True)
        attempt = await _attempt(session, intent_id)
        if attempt is None or attempt.state != "unknown" or attempt.provider_reference is not None:
            return _noop
        request = _stored_request(intent, attempt)
        adapter = _adapter(adapters, attempt.adapter_key, request, publish=False)
        if not isinstance(adapter, PublicationURLVerifier):
            raise InvalidJobPayload("Адаптер не поддерживает сверку по ссылке на пост")
        expected = (attempt.id, attempt.send_number, attempt.state)
        reserved_at = as_utc(attempt.reserved_at)

    try:
        async with _operation_timeout(lease):
            received = await adapter.verify_publication_url(request, url, reserved_at=reserved_at)
    except (OSError, TimeoutError):
        raise RetryJob(utc_now() + _RECONCILE_DELAY) from None
    if not isinstance(received, ControlObservation):
        raise InvalidJobPayload("Адаптер вернул недействительный результат сверки")
    try:
        observation = ControlObservation.model_validate(received.model_dump())
    except ValidationError:
        raise InvalidJobPayload("Адаптер вернул недействительный результат сверки") from None
    if (
        observation.attempt_id != request.attempt_id
        or observation.destination_url != request.destination_url
    ):
        raise InvalidJobPayload("Ссылка не подтвердила эту автоматическую отправку")
    if observation.state == "unknown" and observation.retry_at is not None:
        raise RetryJob(observation.next_check_at(utc_now() + _RECONCILE_DELAY))
    if observation.state != "published" or observation.provider_post_id is None:
        raise InvalidJobPayload("Ссылка не подтвердила эту автоматическую отправку")
    async with sessions.begin() as session:
        if not await lock_current_lease(session, lease, now=utc_now()):
            raise LostLease
        await _observe(session, intent_id, expected, observation)
    return _noop


def build_automatic_delivery_handler(
    adapters: Mapping[str, AutomaticDeliveryAdapter], *, admit: _Admission
) -> PreparedHandler:
    async def prepare(sessions: async_sessionmaker[AsyncSession], lease: Lease) -> Handler:
        intent_id = _intent_id(lease)
        trusted = dict(adapters)
        if "publication_url" in lease.payload:
            return await _verify_evidence(sessions, lease, intent_id, trusted)
        try:
            async with sessions.begin() as session:
                if not await lock_current_lease(session, lease, now=utc_now()):
                    raise LostLease
                intent = await _intent(session, intent_id)
                if intent.cancelled_at is not None:
                    return _noop
                attempt = await _attempt(session, intent_id)
                if attempt is not None and attempt.state == "absent":
                    if attempt.rejection == "invalid_post":
                        return _noop
                    if (
                        attempt.retry_not_before is not None
                        and attempt.retry_not_before > utc_now()
                    ):
                        raise DeferJob(attempt.retry_not_before)
                publish = attempt is None or attempt.state == "absent"
                if publish:
                    attempt, request, adapter = await _reserve(
                        session, intent, attempt, trusted, admit
                    )
                    # Долгий допуск мог исчерпать время. Откатить резерв и квоту до отправки.
                    if lease.batch_deadline is not None and lease.operation_seconds is not None:
                        remaining = min(
                            lease.batch_deadline - asyncio.get_running_loop().time(),
                            (as_utc(lease.expires_at) - utc_now()).total_seconds(),
                        )
                        if remaining < lease.operation_seconds * 1.05:
                            raise DeferJob(utc_now() + _RECONCILE_DELAY)
                else:
                    intent = await _intent(session, intent_id, lock=True)
                    attempt = await _attempt(session, intent_id)
                    if attempt is None or attempt.state == "absent":
                        raise RetryJob(utc_now() + _RECONCILE_DELAY)
                    if attempt.state == "published":
                        return _noop
                    request = _stored_request(intent, attempt)
                    adapter = _adapter(trusted, attempt.adapter_key, request, publish=False)
                expected = (attempt.id, attempt.send_number, attempt.state)
                reference = attempt.provider_reference
        except (_DeliveryCancelled, ApprovalReplaced):
            return _noop
        except ChannelExcluded:
            return _finish_excluded_channel
        except PublicationDeferred:
            raise DeferJob(utc_now() + _RECONCILE_DELAY) from None
        except (AuthorizationError, PublicationConflict):
            raise InvalidJobPayload("Автоматический выпуск не прошёл проверку допуска") from None

        async with sessions.begin() as session:
            if not await lock_current_lease(session, lease, now=utc_now()):
                raise LostLease
        try:
            async with _operation_timeout(lease, publish=publish):
                received = (
                    await adapter.publish(request)
                    if publish
                    else await adapter.lookup(request, reference)
                )
        except (OSError, TimeoutError):
            received = ControlObservation(
                attempt_id=request.attempt_id,
                destination_url=request.destination_url,
                state="unknown",
            )
        try:
            if not isinstance(received, ControlObservation):
                raise RetryJob(utc_now() + _RECONCILE_DELAY)
            observation = ControlObservation.model_validate(received.model_dump())
        except ValidationError:
            raise RetryJob(utc_now() + _RECONCILE_DELAY) from None
        if (
            observation.attempt_id != request.attempt_id
            or observation.destination_url != request.destination_url
        ):
            raise RetryJob(utc_now() + _RECONCILE_DELAY)
        observation = observation.delivery_result(
            publishing=publish, previous_reference=reference, now=utc_now()
        )

        async with sessions.begin() as session:
            if not await lock_current_lease(session, lease, now=utc_now()):
                raise LostLease
            await _observe(session, intent_id, expected, observation)
        if observation.rejection == "invalid_post":
            return _noop
        if observation.rejection is not None:
            raise DeferJob(observation.retry_after_refusal(utc_now()))
        if observation.state in {"accepted", "unknown"} and editor_confirms_delivery(adapter):
            return _noop
        if observation.retry_at is not None and observation.state == "unknown":
            raise DeferJob(observation.next_check_at(utc_now() + _RECONCILE_DELAY))
        if observation.state != "published":
            raise RetryJob(observation.next_check_at(utc_now() + _RECONCILE_DELAY))
        return _noop

    started = (
        select(AutomaticDeliveryAttempt.id)
        .where(
            AutomaticDeliveryAttempt.intent_id.cast(String) == Job.payload["intent_id"].as_string(),
            AutomaticDeliveryAttempt.state.in_(OCCUPIED_AUTOMATIC_STATES),
        )
        .correlate(Job)
        .exists()
    )
    return PreparedHandler(
        prepare,
        operation_seconds=_OPERATION_SECONDS,
        short_batch_filter=Job.payload["publication_url"].as_string().is_not(None) | started,
    )
