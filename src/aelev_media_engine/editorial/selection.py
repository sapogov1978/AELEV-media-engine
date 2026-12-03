import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.model_admission import record_model_admission
from aelev_media_engine.editorial.selection_models import EditorialSelection
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import Lease, enqueue, utc_now
from aelev_media_engine.sources.editorial import (
    _locked_editorial_source,
    eligible_selection_revisions,
)
from aelev_media_engine.sources.models import Source, SourceRevision
from aelev_media_engine.sources.schemas import Label, SourceKind, SourceOperation
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
)
from aelev_media_engine.worker import (
    Handler,
    InvalidJobPayload,
    LostLease,
    PreparedHandler,
    RetryJob,
)

SELECTION_KIND = "editorial.selection"
_TEXT_LIMIT = 12_000
_MODEL_ADMISSION = "selection.model_admitted"
_REQUIRED_OPERATIONS = (SourceOperation.STORE, SourceOperation.MODEL)

type SelectionTopic = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)
]
type SelectionAdmission = Callable[[], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class SelectionRequest:
    topics: tuple[SelectionTopic, ...]
    title: str | None = field(repr=False)
    text: str | None = field(repr=False)


class SelectionResult(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )

    topic: SelectionTopic | None
    reason: Label = Field(repr=False)


class SelectionProvider(Protocol):
    @property
    def selection_topics(self) -> tuple[SelectionTopic, ...]: ...

    async def select_external(
        self, request: SelectionRequest, admit: SelectionAdmission
    ) -> SelectionResult | None: ...


@dataclass(frozen=True, slots=True)
class _Input:
    request: SelectionRequest
    deadline: datetime


async def enqueue_due_selection(session: AsyncSession, now: datetime, limit: int) -> None:
    """Поставить свежие ревизии в отбор один раз для текущей политики."""
    queued = exists().where(
        Job.kind == SELECTION_KIND,
        Job.idempotency_key == func.concat(SourceRevision.id, ":", Source.policy_version),
    )
    rows = await session.execute(eligible_selection_revisions(now).where(~queued).limit(limit))
    for revision_id, policy_version in rows:
        await enqueue(
            session,
            kind=SELECTION_KIND,
            idempotency_key=f"{revision_id}:{policy_version}",
            payload={"revision_id": str(revision_id), "policy_version": policy_version},
            now=now,
        )


def _job_payload(lease: Lease) -> tuple[UUID, int]:
    revision = lease.payload.get("revision_id")
    policy = lease.payload.get("policy_version")
    if (
        set(lease.payload) != {"revision_id", "policy_version"}
        or not isinstance(revision, str)
        or type(policy) is not int
        or policy <= 0
    ):
        raise InvalidJobPayload("Задача отбора требует ревизию и версию допуска")
    try:
        return UUID(revision), policy
    except ValueError:
        raise InvalidJobPayload("Недопустимый идентификатор ревизии") from None


async def _input(
    session: AsyncSession, revision_id: UUID, policy: int, topics: tuple[SelectionTopic, ...]
) -> _Input | None:
    try:
        access = await _locked_editorial_source(
            session, revision_id, operations=_REQUIRED_OPERATIONS
        )
    except (SourceConflict, SourceNotFound, SourcePermissionDenied):
        return None
    source = access.source
    now = utc_now()
    if (
        access.policy_version != policy
        or source.kind is not SourceKind.EXTERNAL
        or source.published_at is None
        or source.published_at > now
        or source.expires_at is None
        or await session.get(EditorialSelection, (revision_id, policy)) is not None
    ):
        return None
    deadline = min(source.expires_at, access.credential_expires_at or source.expires_at)
    if deadline <= now:
        return None
    title, text = (
        await session.execute(
            select(SourceRevision.title, SourceRevision.text).where(
                SourceRevision.id == revision_id
            )
        )
    ).one()
    if title is None and text is None:
        return None
    return _Input(SelectionRequest(topics, title, text[:_TEXT_LIMIT] if text else None), deadline)


async def _skip_selection(_session: AsyncSession, _lease: Lease) -> None:
    pass


def build_selection_handler(provider: SelectionProvider) -> PreparedHandler:
    topics = provider.selection_topics

    async def prepare(sessions: async_sessionmaker[AsyncSession], lease: Lease) -> Handler:
        revision, policy = _job_payload(lease)
        async with sessions.begin() as session:
            original = await _input(session, revision, policy, topics)
        if original is None:
            return _skip_selection

        admitted = False

        async def admit() -> bool:
            nonlocal admitted
            async with sessions.begin() as session:
                if await _input(session, revision, policy, topics) != original:
                    return False
                admitted = await record_model_admission(
                    session, lease, action=_MODEL_ADMISSION, expires_at=original.deadline
                )
                return admitted

        remaining = (lease.expires_at - utc_now()).total_seconds()
        if remaining <= 0:
            raise LostLease
        try:
            async with asyncio.timeout(min(remaining, 20.0)):
                received = await provider.select_external(original.request, admit)
        except (LostLease, RetryJob):
            raise
        except Exception:
            raise RuntimeError("Поставщик автоматического отбора недоступен") from None
        if received is None or not admitted:
            return _skip_selection
        try:
            result = SelectionResult.model_validate(received)
        except ValidationError:
            raise RuntimeError("Недопустимый результат автоматического отбора") from None
        if result.topic is not None and result.topic not in topics:
            raise RuntimeError("Тема отсутствует в редакционном списке")

        async def apply(session: AsyncSession, _lease: Lease) -> None:
            if await _input(session, revision, policy, topics) != original:
                return
            session.add(
                EditorialSelection(
                    revision_id=revision,
                    policy_version=policy,
                    topic=result.topic,
                    reason=result.reason,
                    created_at=utc_now(),
                )
            )

        return apply

    return PreparedHandler(prepare)
