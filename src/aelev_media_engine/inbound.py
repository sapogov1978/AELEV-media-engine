import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from math import ceil
from typing import Literal, Self, cast
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import ClientDisconnect

from aelev_media_engine.inbound_models import InboundEvent, InboundProvider, InboundTickBatch
from aelev_media_engine.job_handlers import JOB_HANDLERS
from aelev_media_engine.jobs import Lease, as_utc, utc_now
from aelev_media_engine.publication.viber_webhook import resolve_viber_webhook_token
from aelev_media_engine.scheduling import schedule_for
from aelev_media_engine.security.credentials import (
    CredentialConfigurationError,
    CredentialUnavailable,
)
from aelev_media_engine.worker import BatchProgress, Clock, JobHandler, run_batch

TELEGRAM_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,256}")
GITHUB_EVENT = re.compile(r"[a-z][a-z0-9_]{0,63}")
TICK_TIMESTAMP = re.compile(r"[0-9]{1,12}")
TICK_WINDOW_SECONDS = 300
BODY_TIMEOUT_SECONDS = 10.0
EMPTY_BODY_SHA256 = hashlib.sha256(b"").hexdigest()
_TICK_REPLAY_WAIT_SECONDS = 1.0
_TICK_REPLAY_POLL_SECONDS = 0.1
_TICK_LEASE_MARGIN = timedelta(seconds=30)
_TICK_JOB_LEASE = timedelta(seconds=60)

logger = logging.getLogger(__name__)

type WebhookCallback = Callable[[AsyncSession, str, bytes, datetime], Awaitable[None]]


class InboundSettings(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    github_webhook_secret: SecretStr | None = None
    telegram_webhook_secret: SecretStr | None = None
    tick_secret: SecretStr | None = None
    webhook_max_bytes: int = Field(default=1_048_576, ge=1, le=25_000_000)
    tick_max_jobs: int = Field(default=20, ge=1, le=100)
    tick_max_seconds: float = Field(default=30, gt=0, le=60)

    @field_validator("telegram_webhook_secret")
    @classmethod
    def validate_telegram_secret(cls, value: SecretStr | None) -> SecretStr | None:
        if (
            value
            and value.get_secret_value()
            and not TELEGRAM_TOKEN.fullmatch(value.get_secret_value())
        ):
            raise ValueError("Недопустимый формат секрета вебхука Telegram")
        return value

    @classmethod
    def from_environment(cls) -> Self:
        names = {
            "github_webhook_secret": "AELEV_MEDIA_GITHUB_WEBHOOK_SECRET",
            "telegram_webhook_secret": "AELEV_MEDIA_TELEGRAM_WEBHOOK_SECRET",
            "tick_secret": "AELEV_MEDIA_TICK_SECRET",
            "webhook_max_bytes": "AELEV_MEDIA_WEBHOOK_MAX_BYTES",
            "tick_max_jobs": "AELEV_MEDIA_TICK_MAX_JOBS",
            "tick_max_seconds": "AELEV_MEDIA_TICK_MAX_SECONDS",
        }
        return cls.model_validate(
            {name: value for name, key in names.items() if (value := os.environ.get(key))}
        )


class WebhookResponse(BaseModel):
    status: Literal["accepted", "duplicate"]


class TickResponse(BaseModel):
    status: Literal["processed", "duplicate"]
    claimed: int = 0
    succeeded: int = 0
    failed: int = 0
    exhausted: int = 0
    lost_lease: int = 0
    timed_out: bool = False


@dataclass(frozen=True, slots=True)
class TickLease:
    event_id: UUID
    token: UUID
    jobs_left: int


class TickState(StrEnum):
    COMPLETED = "completed"


@dataclass(frozen=True, slots=True)
class TickBusy:
    lease_expires_at: datetime


class TickLeaseLost(RuntimeError):
    """Порция потеряла право подтверждать обработку сигнала."""


def build_inbound_router(
    sessions: async_sessionmaker[AsyncSession],
    settings: InboundSettings,
    *,
    clock: Clock = utc_now,
    webhook_callbacks: Mapping[InboundProvider, WebhookCallback] | None = None,
    job_handlers: Mapping[str, JobHandler] = JOB_HANDLERS,
    automatic_adapter_keys: frozenset[str] = frozenset(),
) -> APIRouter:
    router = APIRouter()
    callbacks = dict(webhook_callbacks or {})
    schedule_due = schedule_for(job_handlers, automatic_adapter_keys=automatic_adapter_keys)

    @router.post(
        "/webhooks/github",
        tags=["webhooks"],
        status_code=202,
        responses={200: {"model": WebhookResponse}},
    )
    async def github(request: Request, response: Response) -> WebhookResponse:
        secret = _configured_secret(settings.github_webhook_secret)
        signature = _auth_header(request, "X-Hub-Signature-256")
        body = await _read_body(request, settings.webhook_max_bytes)
        _verify_hmac(secret, signature, body)

        delivery = _uuid_header(request, "X-GitHub-Delivery")
        event_name = _single_header(request, "X-GitHub-Event")
        if delivery is None or event_name is None or not GITHUB_EVENT.fullmatch(event_name):
            raise HTTPException(400, "Некорректные заголовки доставки GitHub")

        accepted = await _store_event(
            sessions, "github", delivery, event_name, body, clock(), callbacks.get("github")
        )
        return _webhook_response(accepted, response)

    @router.post(
        "/webhooks/telegram",
        tags=["webhooks"],
        status_code=202,
        responses={200: {"model": WebhookResponse}},
    )
    async def telegram(request: Request, response: Response) -> WebhookResponse:
        secret = _configured_secret(settings.telegram_webhook_secret)
        supplied = _auth_header(request, "X-Telegram-Bot-Api-Secret-Token")
        if not hmac.compare_digest(supplied.encode("utf-8"), secret):
            raise HTTPException(401, "Подлинность запроса не подтверждена")

        body = await _read_body(request, settings.webhook_max_bytes)
        update_id = _telegram_update_id(body)
        accepted = await _store_event(
            sessions, "telegram", update_id, "update", body, clock(), callbacks.get("telegram")
        )
        return _webhook_response(accepted, response)

    @router.post(
        "/webhooks/viber/{credential_id:uuid}",
        tags=["webhooks"],
        summary="Подтвердить доступность webhook Viber",
    )
    async def viber(credential_id: UUID, request: Request) -> Response:
        signature = _auth_header(request, "X-Viber-Content-Signature")
        body = await _read_body(request, min(settings.webhook_max_bytes, 16_384))
        try:
            async with sessions() as session:
                token = await resolve_viber_webhook_token(session, credential_id)
        except CredentialUnavailable:
            raise HTTPException(401, "Подлинность запроса не подтверждена") from None
        except (CredentialConfigurationError, SQLAlchemyError):
            raise HTTPException(503, "Входящий маршрут Viber недоступен") from None
        expected = hmac.digest(token.get_secret_value().encode(), body, "sha256").hex()
        if not hmac.compare_digest(signature.encode(), expected.encode()):
            raise HTTPException(401, "Подлинность запроса не подтверждена")
        try:
            data = json.loads(body)
        except ValueError:
            raise HTTPException(400, "Некорректное событие Viber") from None
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("event"), str)
            or not data["event"]
        ):
            raise HTTPException(400, "Некорректное событие Viber")
        # Подтверждение доступности не меняет статус публикации.
        return Response(status_code=200)

    @router.post("/internal/tick", include_in_schema=False)
    async def tick(request: Request) -> TickResponse:
        secret = _configured_secret(settings.tick_secret)
        accepted_at = as_utc(clock())
        tick_id = _verify_tick(request, secret, accepted_at)
        await _read_body(request, 0, overflow_status=400)

        try:
            lease = await _wait_for_tick(sessions, settings, tick_id, accepted_at, clock)
        except SQLAlchemyError as error:
            logger.warning("Недоступен журнал сигнала %s (%s)", tick_id, type(error).__name__)
            raise HTTPException(503, "Журнал входящих событий недоступен") from None
        if lease is TickState.COMPLETED:
            return TickResponse(status="duplicate")
        if isinstance(lease, TickBusy):
            remaining = (lease.lease_expires_at - as_utc(clock())).total_seconds()
            raise HTTPException(
                503,
                "Сигнал планировщика уже обрабатывается",
                headers={"Retry-After": str(max(1, ceil(remaining)))},
            )

        async def checkpoint(session: AsyncSession, progress: BatchProgress | Lease) -> None:
            await _checkpoint_tick(session, lease, progress, as_utc(clock()))

        try:
            result = await run_batch(
                sessions,
                job_handlers,
                max_jobs=lease.jobs_left,
                max_seconds=settings.tick_max_seconds,
                lease_for=_TICK_JOB_LEASE,
                clock=clock,
                schedule_due=schedule_due,
                checkpoint=checkpoint,
            )
            if result.timed_out:
                async with sessions.begin() as session:
                    await _checkpoint_tick(
                        session,
                        lease,
                        BatchProgress.DRAINED,
                        as_utc(clock()),
                        allow_completed=True,
                    )
        except (SQLAlchemyError, TickLeaseLost) as error:
            logger.warning("Не подтверждена порция сигнала %s (%s)", tick_id, type(error).__name__)
            try:
                await _release_tick(sessions, lease)
            except SQLAlchemyError as release_error:
                logger.warning(
                    "Не снята аренда сигнала %s (%s)", tick_id, type(release_error).__name__
                )
            raise HTTPException(503, "Обработка очереди недоступна") from None
        return TickResponse(status="processed", **asdict(result))

    return router


async def _read_body(request: Request, limit: int, *, overflow_status: int = 413) -> bytes:
    body = bytearray()
    try:
        async with asyncio.timeout(BODY_TIMEOUT_SECONDS):
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    raise HTTPException(overflow_status, "Недопустимый размер тела запроса")
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "Превышено время чтения запроса") from None
    except ClientDisconnect:
        raise HTTPException(400, "Тело запроса передано не полностью") from None
    return bytes(body)


def _single_header(request: Request, name: str) -> str | None:
    values = request.headers.getlist(name)
    return values[0] if len(values) == 1 else None


def _auth_header(request: Request, name: str) -> str:
    value = _single_header(request, name)
    if not value:
        raise HTTPException(401, "Подлинность запроса не подтверждена")
    return value


def _configured_secret(secret: SecretStr | None) -> bytes:
    if secret is None or not secret.get_secret_value():
        raise HTTPException(503, "Входящий маршрут недоступен")
    return secret.get_secret_value().encode("utf-8")


def _verify_hmac(secret: bytes, signature: str, body: bytes) -> None:
    expected = b"sha256=" + hmac.digest(secret, body, "sha256").hex().encode("ascii")
    if not hmac.compare_digest(signature.encode("utf-8"), expected):
        raise HTTPException(401, "Подлинность запроса не подтверждена")


def _uuid_header(request: Request, name: str) -> str | None:
    value = _single_header(request, name)
    if value is None or len(value) != 36:
        return None
    try:
        parsed = str(UUID(value))
    except ValueError:
        return None
    return parsed if parsed == value.lower() else None


def _telegram_update_id(body: bytes) -> str:
    try:
        update = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        raise HTTPException(400, "Некорректное событие Telegram") from None

    update_id = update.get("update_id") if isinstance(update, dict) else None
    if type(update_id) is not int or not 1 <= update_id <= 2**63 - 1:
        raise HTTPException(400, "Некорректный идентификатор события Telegram")
    return str(update_id)


def _verify_tick(request: Request, secret: bytes, now: datetime) -> str:
    tick_id = _auth_header(request, "X-AELEV-Tick-ID")
    timestamp = _auth_header(request, "X-AELEV-Tick-Timestamp")
    signature = _auth_header(request, "X-AELEV-Tick-Signature")
    if _uuid_header(request, "X-AELEV-Tick-ID") != tick_id or not TICK_TIMESTAMP.fullmatch(
        timestamp
    ):
        raise HTTPException(401, "Подлинность запроса не подтверждена")
    if abs(int(timestamp) - int(now.timestamp())) > TICK_WINDOW_SECONDS:
        raise HTTPException(401, "Подлинность запроса не подтверждена")

    envelope = f"v1\n{timestamp}\n{tick_id}\n{EMPTY_BODY_SHA256}".encode()
    _verify_hmac(secret, signature, envelope)
    return tick_id


async def _insert_event(
    session: AsyncSession,
    provider: InboundProvider,
    external_id: str,
    event_name: str,
    body_sha256: str,
    now: datetime,
) -> UUID | None:
    statement = (
        insert(InboundEvent)
        .values(
            id=uuid4(),
            provider=provider,
            external_id=external_id,
            event_name=event_name,
            body_sha256=body_sha256,
            accepted_at=as_utc(now),
        )
        .on_conflict_do_nothing(constraint="uq_inbound_events_provider_id")
        .returning(InboundEvent.id)
    )
    return cast(UUID | None, await session.scalar(statement))


async def _store_event(
    sessions: async_sessionmaker[AsyncSession],
    provider: InboundProvider,
    external_id: str,
    event_name: str,
    body: bytes,
    now: datetime,
    callback: WebhookCallback | None = None,
) -> bool:
    try:
        async with sessions.begin() as session:
            created = await _insert_event(
                session, provider, external_id, event_name, hashlib.sha256(body).hexdigest(), now
            )
            if created is not None and callback is not None:
                await callback(session, event_name, body, as_utc(now))
    except SQLAlchemyError:
        raise HTTPException(503, "Журнал входящих событий недоступен") from None
    return created is not None


async def _claim_tick(
    sessions: async_sessionmaker[AsyncSession],
    settings: InboundSettings,
    tick_id: str,
    accepted_at: datetime,
    clock: Clock,
) -> TickLease | TickState | TickBusy:
    async with sessions.begin() as session:
        created = await _insert_event(
            session, "tick", tick_id, "tick", EMPTY_BODY_SHA256, accepted_at
        )
        batch: InboundTickBatch | None
        if created is not None:
            batch = InboundTickBatch(event_id=created, jobs_left=settings.tick_max_jobs)
            session.add(batch)
        else:
            batch = await session.scalar(
                select(InboundTickBatch)
                .join(InboundEvent)
                .where(InboundEvent.provider == "tick", InboundEvent.external_id == tick_id)
                .with_for_update(of=InboundTickBatch)
            )
            # Сигналы, принятые до появления состояния обработки, остаются в журнале.
            if batch is None or batch.completed_at is not None:
                return TickState.COMPLETED
        now = as_utc(clock())
        if batch.lease_expires_at is not None and batch.lease_expires_at > now:
            return TickBusy(batch.lease_expires_at)
        token = batch.lease_token = uuid4()
        batch.lease_expires_at = (
            now + timedelta(seconds=settings.tick_max_seconds) + _TICK_LEASE_MARGIN
        )
        return TickLease(batch.event_id, token, batch.jobs_left)


async def _wait_for_tick(
    sessions: async_sessionmaker[AsyncSession],
    settings: InboundSettings,
    tick_id: str,
    accepted_at: datetime,
    clock: Clock,
) -> TickLease | TickState | TickBusy:
    lease = await _claim_tick(sessions, settings, tick_id, accepted_at, clock)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _TICK_REPLAY_WAIT_SECONDS
    while isinstance(lease, TickBusy) and loop.time() < deadline:
        await asyncio.sleep(min(_TICK_REPLAY_POLL_SECONDS, max(0, deadline - loop.time())))
        lease = await _claim_tick(sessions, settings, tick_id, accepted_at, clock)
    return lease


async def _checkpoint_tick(
    session: AsyncSession,
    lease: TickLease,
    progress: BatchProgress | Lease,
    now: datetime,
    *,
    allow_completed: bool = False,
) -> None:
    batch = await session.get(InboundTickBatch, lease.event_id, with_for_update=True)
    if allow_completed and batch is not None and batch.completed_at is not None:
        return
    if (
        batch is None
        or batch.lease_token != lease.token
        or batch.lease_expires_at is None
        or batch.lease_expires_at <= now
    ):
        raise TickLeaseLost
    if isinstance(progress, Lease):
        batch.lease_expires_at = max(batch.lease_expires_at, progress.expires_at)
        return
    if progress is BatchProgress.DRAINED or batch.jobs_left == 1:
        batch.completed_at = now
        batch.jobs_left = 0
        batch.lease_token = batch.lease_expires_at = None
    else:
        batch.jobs_left -= 1


async def _release_tick(sessions: async_sessionmaker[AsyncSession], lease: TickLease) -> None:
    async with sessions.begin() as session:
        await session.execute(
            update(InboundTickBatch)
            .where(
                InboundTickBatch.event_id == lease.event_id,
                InboundTickBatch.lease_token == lease.token,
            )
            .values(lease_token=None, lease_expires_at=None)
        )


def _webhook_response(accepted: bool, response: Response) -> WebhookResponse:
    if accepted:
        return WebhookResponse(status="accepted")
    response.status_code = 200
    return WebhookResponse(status="duplicate")
