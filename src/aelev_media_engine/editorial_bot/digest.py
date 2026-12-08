import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal, Self
from uuid import UUID

import httpcore
from pydantic import (
    BaseModel,
    ConfigDict,
    JsonValue,
    SecretStr,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy import DateTime, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.queues import (
    QueueState,
    read_development_queue,
    read_external_queue,
)
from aelev_media_engine.editorial.selection_models import EditorialSelection
from aelev_media_engine.editorial_bot.dialog_keys import dialog_button
from aelev_media_engine.editorial_bot.digest_models import EditorialBotDelivery
from aelev_media_engine.editorial_bot.settings import EditorialBotSettings
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import Lease, as_utc, enqueue, lock_current_lease, utc_now
from aelev_media_engine.publication.models import DELIVERY_CONTROL_ID, PublicationDeliveryControl
from aelev_media_engine.runtime_environment import runtime_environment
from aelev_media_engine.security import egress
from aelev_media_engine.security.access import Principal, principal_for_actor, record_audit
from aelev_media_engine.security.models import EDITOR_ROLES, Actor, ActorRole
from aelev_media_engine.sources.editorial import EditorialSource, list_editorial_sources
from aelev_media_engine.sources.models import Source, SourceRevision
from aelev_media_engine.sources.schemas import SourceKind
from aelev_media_engine.worker import (
    Clock,
    DeferJob,
    Handler,
    InvalidJobPayload,
    LostLease,
    PreparedHandler,
    RetryJob,
)

DIGEST_KIND = "editorial.bot_digest"
_TOKEN = re.compile(r"[1-9][0-9]{0,18}:[A-Za-z0-9_-]{20,128}")
_BOT_ORIGIN = "https://api.telegram.org"
_SCAN_LIMIT = 30
_CARD_LIMIT = 5
_RETRY_SECONDS = 60


class DigestSettings(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    token: SecretStr | None = None
    webhook_secret: SecretStr | None = None
    at: time = time(9)
    urgent_topics: frozenset[str] = frozenset()

    @field_validator("token")
    @classmethod
    def validate_token(cls, token: SecretStr | None) -> SecretStr | None:
        if token is not None and not _TOKEN.fullmatch(token.get_secret_value()):
            raise ValueError("Укажите токен бота редакции")
        return token

    @field_validator("at")
    @classmethod
    def validate_time(cls, value: time) -> time:
        if value.tzinfo is not None or value.second or value.microsecond:
            raise ValueError("Укажите местное время подборки как часы и минуты")
        return value

    @field_validator("urgent_topics")
    @classmethod
    def normalize_topics(cls, topics: frozenset[str]) -> frozenset[str]:
        return frozenset(topic.strip().casefold() for topic in topics if topic.strip())

    @classmethod
    def from_environment(cls) -> Self:
        token = runtime_environment().get("AELEV_MEDIA_EDITORIAL_BOT_TOKEN")
        configured = runtime_environment().get("AELEV_MEDIA_EDITORIAL_BOT_DIGEST_AT") or "09:00"
        topics = runtime_environment().get("AELEV_MEDIA_EDITORIAL_BOT_URGENT_TOPICS") or "[]"
        try:
            urgent_topics = TypeAdapter(list[str]).validate_json(topics)
        except ValidationError:
            raise ValueError("Укажите темы срочных уведомлений в массиве JSON") from None
        return cls.model_validate(
            {
                "token": token or None,
                "webhook_secret": EditorialBotSettings.from_environment().webhook_secret,
                "at": configured,
                "urgent_topics": urgent_topics,
            }
        )


class _Notification(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    actor_id: UUID
    day: date | None = None
    revision_id: UUID | None = None

    @model_validator(mode="after")
    def validate_kind(self) -> Self:
        if (self.day is None) == (self.revision_id is None):
            raise ValueError("Укажите день подборки или карточку срочного уведомления")
        return self

    def key(self) -> str:
        if self.day is not None:
            return f"daily:{self.actor_id}:{self.day}"
        return f"urgent:{self.actor_id}:{self.revision_id}"


@dataclass(frozen=True, slots=True)
class DigestSendResult:
    state: Literal["sent", "unknown", "rejected", "rate_limited"]
    retry_after: int = _RETRY_SECONDS


type DigestSender = Callable[[SecretStr, int, str], Awaitable[DigestSendResult]]


async def _local_now(session: AsyncSession, now: datetime) -> datetime:
    value = await session.scalar(
        select(
            func.timezone(
                PublicationDeliveryControl.editorial_timezone,
                cast(now, DateTime(timezone=True)),
                type_=DateTime(),
            )
        ).where(PublicationDeliveryControl.id == DELIVERY_CONTROL_ID)
    )
    if not isinstance(value, datetime):
        raise RuntimeError("Часовой пояс редакции недоступен")
    return value


async def _urgent_candidates(
    session: AsyncSession,
    candidates: list[EditorialSource],
    settings: DigestSettings,
    now: datetime,
) -> set[UUID]:
    if not settings.urgent_topics:
        return set()
    recent = {
        item.id
        for item in candidates
        if item.candidate_status == "pending"
        and item.published_at is not None
        and now - timedelta(days=1) <= item.published_at <= now
    }
    if not recent:
        return set()
    topics = await session.execute(
        select(EditorialSelection.revision_id, EditorialSelection.topic)
        .join(SourceRevision, SourceRevision.id == EditorialSelection.revision_id)
        .join(Source, Source.id == SourceRevision.source_id)
        .where(
            EditorialSelection.revision_id.in_(recent),
            EditorialSelection.policy_version == Source.policy_version,
        )
    )
    return {
        revision
        for revision, topic in topics
        if topic and topic.casefold() in settings.urgent_topics
    }


def _pending(candidates: list[EditorialSource], now: datetime) -> list[EditorialSource]:
    return [
        item
        for item in candidates
        if item.candidate_status == "pending"
        and item.published_at is not None
        and item.published_at <= now
        and item.expires_at is not None
        and item.expires_at > now
    ]


async def enqueue_due_editorial_digest(
    session: AsyncSession, now: datetime, limit: int, *, settings: DigestSettings
) -> None:
    if settings.token is None or limit < 1:
        return
    local = await _local_now(session, now)
    daily_due = local.time() >= settings.at
    if not daily_due and not settings.urgent_topics:
        return
    actors = (
        await session.scalars(
            select(Actor.id)
            .join(ActorRole)
            .where(
                Actor.enabled, Actor.telegram_user_id.is_not(None), ActorRole.role.in_(EDITOR_ROLES)
            )
            .distinct()
            .order_by(Actor.id)
        )
    ).all()
    if not actors:
        return

    urgent_ids: list[UUID] = []
    if settings.urgent_topics:
        candidates = await list_editorial_sources(
            session, kind=SourceKind.EXTERNAL, limit=_SCAN_LIMIT
        )
        urgent = await _urgent_candidates(session, _pending(candidates, now), settings, now)
        urgent_ids = [item.id for item in candidates if item.id in urgent]
    work = [
        _Notification(actor_id=actor_id, revision_id=revision_id)
        for revision_id in urgent_ids
        for actor_id in actors
    ]
    if daily_due:
        work.extend(_Notification(actor_id=actor_id, day=local.date()) for actor_id in actors)
    if not work:
        return
    keys = [item.key() for item in work]
    existing = set(
        await session.scalars(
            select(Job.idempotency_key).where(
                Job.kind == DIGEST_KIND, Job.idempotency_key.in_(keys)
            )
        )
    )
    for item, key in [
        (item, key) for item, key in zip(work, keys, strict=True) if key not in existing
    ][:limit]:
        await enqueue(
            session,
            kind=DIGEST_KIND,
            idempotency_key=key,
            payload=item.model_dump(mode="json", exclude_none=True),
            now=now,
        )


def _source_label(source: EditorialSource) -> str:
    name = " ".join(source.source_name.split())
    return (name[:119].rstrip() + "…" if len(name) > 120 else name) or "Внешний источник"


def _notification_button(
    item: _Notification, webhook_secret: SecretStr | None
) -> dict[str, JsonValue] | None:
    if webhook_secret is None:
        return None
    secret = webhook_secret.get_secret_value().encode()
    if item.revision_id is not None:
        return dialog_button(
            secret, item.actor_id, "Открыть материал", "candidate", item.revision_id
        )
    return dialog_button(secret, item.actor_id, "Открыть входящие", "incoming")


async def _notification_text(
    session: AsyncSession,
    principal: Principal,
    item: _Notification,
    settings: DigestSettings,
    now: datetime,
) -> str | None:
    review = 0
    if item.day is not None:
        local = await _local_now(session, now)
        if item.day != local.date() or local.time() < settings.at:
            return None
        external = await read_external_queue(session, principal, limit=_SCAN_LIMIT, offset=0)
        candidates = _pending(external.candidates, now)
        review = sum(row.state is QueueState.REVIEW_PENDING for row in external.items)
    else:
        sources = await list_editorial_sources(session, kind=SourceKind.EXTERNAL, limit=_SCAN_LIMIT)
        candidates = _pending(sources, now)
    urgent = await _urgent_candidates(session, candidates, settings, now)
    if item.revision_id is not None:
        source = next((row for row in candidates if row.id == item.revision_id), None)
        if source is None or source.id not in urgent:
            return None
        return f"Срочный материал\n\n{_source_label(source)}"

    development = await read_development_queue(session, principal, limit=_SCAN_LIMIT, offset=0)
    waiting = sum(row.state is QueueState.REVIEW_PENDING for row in development.items)
    if not candidates and not (waiting or review):
        return None
    oldest = datetime.min.replace(tzinfo=UTC)
    ordered = sorted(
        candidates,
        key=lambda row: (row.id in urgent, row.published_at or oldest, row.id),
        reverse=True,
    )
    rows = ["Подборка редакции"]
    if waiting or review:
        rows.append(f"Ждут проверки. Новости разработки — {waiting}. Внешние черновики — {review}.")
    for candidate in ordered[:_CARD_LIMIT]:
        label = _source_label(candidate)
        if candidate.id in urgent:
            label = f"Срочно · {label}"
        rows.append(label)
    return "\n\n".join(rows)


async def _telegram_retry_after(response: httpcore.Response) -> int:
    values = egress._header_values(response, b"retry-after")
    delay = max((int(value) for value in values if re.fullmatch(rb"[0-9]{1,9}", value)), default=0)
    body = bytearray()
    try:
        async with asyncio.timeout(1):
            async for chunk in response.aiter_stream():
                if len(body) + len(chunk) > 16_384:
                    return delay or _RETRY_SECONDS
                body.extend(chunk)
        content = json.loads(body)
    except (
        TimeoutError,
        httpcore.TimeoutException,
        httpcore.NetworkError,
        ValueError,
        RecursionError,
    ):
        return delay or _RETRY_SECONDS
    parameters = content.get("parameters") if isinstance(content, dict) else None
    seconds = parameters.get("retry_after") if isinstance(parameters, dict) else None
    if type(seconds) is int and 0 < seconds <= 2**31 - 1:
        delay = max(delay, seconds)
    return delay or _RETRY_SECONDS


async def _send_to_editor(
    token: SecretStr, chat_id: int, text: str, *, button: dict[str, JsonValue] | None = None
) -> DigestSendResult:
    endpoint = egress._parse_endpoint(f"{_BOT_ORIGIN}/sendMessage")
    payload: dict[str, JsonValue] = {
        "chat_id": chat_id,
        "text": text,
        "link_preview_options": {"is_disabled": True},
    }
    if button is not None:
        payload["reply_markup"] = {"inline_keyboard": [[button]]}
    content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    secret = token.get_secret_value()
    if not _TOKEN.fullmatch(secret) or secret.encode("ascii") in content:
        return DigestSendResult("rejected")
    types = frozenset({"application/json"})
    headers = {
        **egress._request_headers(None, types),
        "host": endpoint.authority,
        "content-type": "application/json",
        "content-length": str(len(content)),
    }
    log_context = egress._EXTERNAL_REQUEST.set(True)
    try:
        async with asyncio.timeout(5):
            addresses = await egress._addresses(endpoint)
            async with egress._pinned_exchange(
                endpoint,
                addresses,
                ssl_context=httpcore.default_ssl_context(),
                method="POST",
                url=f"{endpoint.origin}/bot{secret}{endpoint.target}",
                headers=headers,
                content=content,
                timeout_seconds=5,
            ) as response:
                if response.status == 429:
                    return DigestSendResult("rate_limited", await _telegram_retry_after(response))
                if response.status in {400, 401, 403, 404}:
                    return DigestSendResult("rejected")
                result = await egress._read_response(response, endpoint, types, 131_072)
                if secret.encode("ascii") in result.body:
                    return DigestSendResult("unknown")
                decoded = json.loads(result.body)
    except (
        TimeoutError,
        httpcore.TimeoutException,
        httpcore.NetworkError,
        httpcore.ProtocolError,
        httpcore.UnsupportedProtocol,
        OSError,
        ValueError,
        RecursionError,
        egress.ExternalRequestError,
    ):
        return DigestSendResult("unknown")
    finally:
        egress._EXTERNAL_REQUEST.reset(log_context)
    message = (
        decoded.get("result") if isinstance(decoded, dict) and decoded.get("ok") is True else None
    )
    chat = message.get("chat") if isinstance(message, dict) else None
    message_id = message.get("message_id") if isinstance(message, dict) else None
    if (
        isinstance(chat, dict)
        and chat.get("id") == chat_id
        and type(message_id) is int
        and message_id > 0
    ):
        return DigestSendResult("sent")
    return DigestSendResult("unknown")


async def _noop(_session: AsyncSession, _lease: Lease) -> None:
    return None


def _record_state(
    session: AsyncSession,
    notification: _Notification,
    delivery: EditorialBotDelivery,
    *,
    now: datetime,
) -> None:
    delivery.observed_at = now
    record_audit(
        session,
        actor_id=notification.actor_id,
        subject_id=delivery.job_id,
        action=f"editorial.digest_{delivery.state}",
        now=now,
    )


def build_digest_handler(
    settings: DigestSettings, *, sender: DigestSender | None = None, clock: Clock = utc_now
) -> PreparedHandler:
    async def prepare(sessions: async_sessionmaker[AsyncSession], lease: Lease) -> Handler:
        try:
            item = _Notification.model_validate(lease.payload)
        except ValidationError:
            raise InvalidJobPayload("Некорректная задача уведомления редакции") from None
        token = settings.token
        if token is None:
            return _noop
        async with sessions.begin() as session:
            now = as_utc(clock())
            if not await lock_current_lease(session, lease, now=now):
                raise LostLease
            delivery = await session.get(EditorialBotDelivery, lease.job_id)
            if delivery is not None and delivery.state == "reserved":
                delivery.state = "unknown"
                _record_state(session, item, delivery, now=now)
                return _noop
            if delivery is not None and delivery.state != "rate_limited":
                return _noop

            actor = await session.get(Actor, item.actor_id, with_for_update={"read": True})
            if actor is None or not actor.enabled or actor.telegram_user_id is None:
                return _noop
            principal = await principal_for_actor(session, actor)
            if not principal.roles.intersection(EDITOR_ROLES):
                return _noop
            text = await _notification_text(session, principal, item, settings, now)
            if text is None:
                return _noop
            cooldown = await session.scalar(select(func.max(EditorialBotDelivery.retry_at)))
            if cooldown is not None and cooldown > now:
                raise DeferJob(cooldown)
            chat_id = actor.telegram_user_id
            if delivery is None:
                delivery = EditorialBotDelivery(
                    job_id=lease.job_id, state="reserved", observed_at=now
                )
                session.add(delivery)
            else:
                delivery.state = "reserved"
                delivery.retry_at = None
            _record_state(session, item, delivery, now=now)

        remaining = (as_utc(lease.expires_at) - as_utc(clock())).total_seconds()
        if remaining <= 0:
            raise LostLease
        try:
            async with asyncio.timeout(remaining):
                if sender is None:
                    button = _notification_button(item, settings.webhook_secret)
                    sent = await _send_to_editor(token, chat_id, text, button=button)
                else:
                    sent = await sender(token, chat_id, text)
        except (TimeoutError, OSError, egress.ExternalRequestError):
            sent = DigestSendResult("unknown")

        async with sessions.begin() as session:
            now = as_utc(clock())
            if not await lock_current_lease(session, lease, now=now):
                raise LostLease
            delivery = await session.get_one(EditorialBotDelivery, lease.job_id)
            delivery.state = sent.state
            retry_at = (
                now + timedelta(seconds=max(1, sent.retry_after))
                if sent.state == "rate_limited"
                else None
            )
            delivery.retry_at = retry_at
            _record_state(session, item, delivery, now=now)
        if retry_at is not None:
            raise RetryJob(retry_at)
        return _noop

    return PreparedHandler(prepare)
