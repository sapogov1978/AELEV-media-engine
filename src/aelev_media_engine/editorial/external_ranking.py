from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Annotated, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.forward_model_policy import (
    ForwardSourcePolicy,
    draft_forwarded_source_policy,
)
from aelev_media_engine.editorial.model_admission import ModelAdmission, record_model_admission
from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.editorial.selection_models import EditorialSelection
from aelev_media_engine.editorial.service import _current_revision, external_expires_at
from aelev_media_engine.jobs import Lease, as_utc, enqueue, utc_now
from aelev_media_engine.publication.models import ExternalPublicationPlan
from aelev_media_engine.sources.editorial import get_editorial_source_for_model
from aelev_media_engine.sources.models import Source, SourceRevision
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
    removed_revision,
)
from aelev_media_engine.worker import (
    Handler,
    InvalidJobPayload,
    LostLease,
    PreparedHandler,
    RetryJob,
)

RANKING_KIND = "editorial.external_ranking"
type Rating = Annotated[int, Field(ge=0, le=10)]


class ExternalRanking(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    trend: Rating
    importance: Rating
    interest: Rating
    trend_supported: bool
    reason: Annotated[str, Field(min_length=1, max_length=400)]

    @property
    def score(self) -> int:
        return self.trend + self.importance + self.interest


@dataclass(frozen=True, slots=True)
class RankingRequest:
    title: str | None = field(repr=False)
    text: str = field(repr=False)
    published_at: datetime
    topic_sources: tuple[tuple[str, int], ...]


class ExternalRankingProvider(Protocol):
    async def rank_external(
        self, request: RankingRequest, admit: ModelAdmission
    ) -> ExternalRanking | None: ...


@dataclass(frozen=True, slots=True)
class _Input:
    request: RankingRequest
    revision_id: UUID
    policy: ForwardSourcePolicy
    expires_at: datetime


async def enqueue_external_ranking(
    session: AsyncSession, plan: ExternalPublicationPlan, now: datetime
) -> None:
    key = f"external-rank:{plan.original_review_id}"
    if plan.requeued_at is not None:
        key += f":{as_utc(plan.requeued_at).isoformat()}"
    await enqueue(
        session,
        kind=RANKING_KIND,
        idempotency_key=key,
        payload={"draft_id": str(plan.draft_id), "review_id": str(plan.original_review_id)},
        now=now,
    )


async def _signals(session: AsyncSession, now: datetime) -> tuple[tuple[str, int], ...]:
    count = func.count(func.distinct(SourceRevision.source_id))
    rows = await session.execute(
        select(EditorialSelection.topic, count)
        .join(SourceRevision, SourceRevision.id == EditorialSelection.revision_id)
        .join(Source, Source.id == SourceRevision.source_id)
        .where(
            Source.kind == "external",
            Source.status == "active",
            Source.access.in_(("public", "authorized")),
            Source.permissions.contains(["model"]),
            Source.policy_version == EditorialSelection.policy_version,
            EditorialSelection.topic.is_not(None),
            SourceRevision.deleted.is_(False),
            ~removed_revision(),
            SourceRevision.published_at >= now - timedelta(days=2),
            SourceRevision.published_at <= now,
        )
        .group_by(EditorialSelection.topic)
        .order_by(count.desc(), EditorialSelection.topic)
        .limit(25)
    )
    return tuple((topic, sources) for topic, sources in rows if topic is not None)


async def _input(session: AsyncSession, draft_id: UUID, review_id: UUID) -> _Input | None:
    from aelev_media_engine.editorial.review import current_translation_approval

    reference = (
        await session.execute(
            select(
                Draft.source_revision_id, Draft.request_id, Draft.source_url, Draft.article_url
            ).where(Draft.id == draft_id)
        )
    ).one_or_none()
    if reference is None:
        return None
    source_revision_id, request_id, source_url, article_url = reference
    access = None
    if source_revision_id is None:
        forwarded = await draft_forwarded_source_policy(
            session, request_id=request_id, source_url=source_url, article_url=article_url
        )
        if forwarded is None:
            return None
        policy = forwarded
    else:
        try:
            access = await get_editorial_source_for_model(
                session, source_revision_id, draft_id=draft_id
            )
        except (SourceConflict, SourceNotFound, SourcePermissionDenied):
            return None
        policy = ((access.source.id, access.policy_version),)

    draft = await session.get(
        Draft, draft_id, with_for_update={"read": True}, populate_existing=True
    )
    plan = await session.get(ExternalPublicationPlan, draft_id, populate_existing=True)
    if (
        draft is None
        or draft.kind is not MaterialKind.EXTERNAL
        or draft.archived_at is not None
        or draft.published_at is None
        or draft.source_revision_id != source_revision_id
        or draft.request_id != request_id
        or draft.source_url != source_url
        or draft.article_url != article_url
        or plan is None
        or plan.original_review_id != review_id
        or plan.score is not None
    ):
        return None
    deadline = external_expires_at(draft.kind, draft.published_at, requeued_at=plan.requeued_at)
    now = utc_now()
    if deadline is None or deadline <= now or draft.published_at > now:
        return None
    if access is not None:
        deadline = min(
            deadline, access.source.expires_at or deadline, access.credential_expires_at or deadline
        )
    if deadline <= now or not await current_translation_approval(session, draft, review_id):
        return None
    revision = await _current_revision(session, draft.id, draft.language)
    if revision is None:
        return None
    return _Input(
        RankingRequest(
            revision.title, revision.text[:12_000], draft.published_at, await _signals(session, now)
        ),
        revision.id,
        policy,
        deadline,
    )


async def _noop(_session: AsyncSession, _lease: Lease) -> None:
    pass


def build_external_ranking_handler(provider: ExternalRankingProvider) -> PreparedHandler:
    async def prepare(sessions: async_sessionmaker[AsyncSession], lease: Lease) -> Handler:
        try:
            draft_id = UUID(str(lease.payload["draft_id"]))
            review_id = UUID(str(lease.payload["review_id"]))
        except (KeyError, ValueError):
            raise InvalidJobPayload("Оценка требует черновик и согласование оригинала") from None
        async with sessions.begin() as session:
            original = await _input(session, draft_id, review_id)
        if original is None:
            return _noop

        admitted = False

        async def admit() -> bool:
            nonlocal admitted
            async with sessions.begin() as session:
                current = await _input(session, draft_id, review_id)
                if current is None or (current.revision_id, current.policy) != (
                    original.revision_id,
                    original.policy,
                ):
                    return False
                admitted = await record_model_admission(
                    session,
                    lease,
                    action="external_ranking.model_admitted",
                    expires_at=current.expires_at,
                )
                return admitted

        remaining = (lease.expires_at - utc_now()).total_seconds()
        if remaining <= 0:
            raise LostLease
        async with asyncio.timeout(min(remaining, 20)):
            result = await provider.rank_external(original.request, admit)
        if result is None or not admitted:
            return _noop
        try:
            ranking = ExternalRanking.model_validate(result)
        except ValidationError:
            raise InvalidJobPayload("Модель вернула неверную оценку") from None
        if not original.request.topic_sources or not ranking.trend_supported:
            ranking = ranking.model_copy(update={"trend": 0, "trend_supported": False})

        async def apply(session: AsyncSession, _lease: Lease) -> None:
            current = await _input(session, draft_id, review_id)
            if current is None:
                return
            locked = await session.get(
                ExternalPublicationPlan, draft_id, with_for_update=True, populate_existing=True
            )
            if locked is None or locked.original_review_id != review_id or locked.score is not None:
                return
            if (current.revision_id, current.policy) != (original.revision_id, original.policy):
                raise RetryJob(utc_now())
            locked.score = ranking.score
            locked.ranking = ranking.model_dump(mode="json")

        return apply

    return PreparedHandler(prepare)
