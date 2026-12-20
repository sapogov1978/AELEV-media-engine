from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import ColumnElement, Nullable, Select, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.development_news import (
    FILTERED_DECISIONS,
    RESELECT_NEWS_KIND,
    Decision,
    DevelopmentProposal,
)
from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.editorial.review import get_review
from aelev_media_engine.editorial.review_models import EditorialReview, ReviewDecision
from aelev_media_engine.editorial.service import current_original_titles, external_expires_at
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.external_quota import read_external_quota
from aelev_media_engine.publication.models import (
    DevelopmentRelease,
    ExternalPublicationPlan,
    ExternalRelease,
    PublicationSchedule,
)
from aelev_media_engine.publication.schemas import ExternalQuotaView
from aelev_media_engine.security.access import Action, Principal, authorize
from aelev_media_engine.sources.editorial import (
    EditorialSource,
    editorial_sources_by_id,
    list_editorial_sources,
)
from aelev_media_engine.sources.models import Source, SourceHistory, SourceRevision
from aelev_media_engine.sources.schemas import SourceKind, SourceOperation
from aelev_media_engine.sources.service import (
    active_development_sources,
    current_development_revisions,
    development_history_ready,
    revision_drafts_deleted,
)


class QueueState(StrEnum):
    PREPARATION_PENDING = "preparation_pending"
    PREPARATION_FAILED = "preparation_failed"
    FILTERED_OUT = "filtered_out"
    NOT_SELECTED = "not_selected"
    REVIEW_PENDING = "review_pending"
    REVIEWED = "reviewed"
    REJECTED = "rejected"
    RELEASE_STARTED = "release_started"
    EXPIRED = "expired"
    DATE_UNKNOWN = "date_unknown"
    FUTURE = "future"
    SOURCE_UNAVAILABLE = "source_unavailable"


@dataclass(frozen=True, slots=True)
class QueueEntry:
    state: QueueState
    draft_id: UUID | None = None
    source_revision_id: UUID | None = None
    url: str | None = None
    source_name: str | None = None
    published_at: datetime | None = None
    expires_at: datetime | None = None
    started_at: datetime | None = None
    title: str | None = None


@dataclass(frozen=True, slots=True)
class DevelopmentQueue:
    history_ready: bool
    blocked_by: QueueEntry | None
    items: list[QueueEntry]


@dataclass(frozen=True, slots=True)
class ExternalQueue:
    quota: ExternalQuotaView
    candidates: list[EditorialSource]
    items: list[QueueEntry]


type _DevelopmentRow = tuple[
    UUID,
    str,
    str,
    datetime | None,
    Decision | None,
    JobState | None,
    UUID | None,
    datetime | None,
    bool,
]
_WAITING_DEVELOPMENT = {
    QueueState.PREPARATION_PENDING,
    QueueState.PREPARATION_FAILED,
    QueueState.REVIEW_PENDING,
    QueueState.REVIEWED,
}


async def _review_state(session: AsyncSession, principal: Principal, draft_id: UUID) -> QueueState:
    review = await get_review(session, principal, draft_id)
    current = review.decision or review.original_decision
    if review.draft.archived_at is not None or (
        current is not None and current.decision is ReviewDecision.REJECTED
    ):
        return QueueState.REJECTED
    return QueueState.REVIEWED if review.decision is not None else QueueState.REVIEW_PENDING


async def _with_queue_titles(session: AsyncSession, entries: list[QueueEntry]) -> list[QueueEntry]:
    # Очередь скрывает адрес и заголовок, когда источник недоступен.
    visible_ids = {
        item.draft_id for item in entries if item.draft_id is not None and item.url is not None
    }
    titles = await current_original_titles(session, visible_ids)
    return [
        replace(item, title=titles.get(item.draft_id))
        if item.draft_id is not None and item.url is not None
        else item
        for item in entries
    ]


def _can_prepare() -> ColumnElement[bool]:
    operations = [SourceOperation.STORE.value, SourceOperation.MODEL.value]
    return (
        (
            DevelopmentProposal.decision.is_(None)
            | DevelopmentProposal.decision.not_in(FILTERED_DECISIONS)
        )
        & SourceRevision.text.is_not(None)
        & Source.permissions.contains(operations)
        & SourceHistory.settings["permissions"].contains(operations)
    )


def _development_rows(sources: list[Source]) -> Select[_DevelopmentRow]:
    return (
        current_development_revisions(sources)
        .where(~revision_drafts_deleted())
        .with_only_columns(
            SourceRevision.id,
            SourceRevision.url,
            SourceRevision.source_name,
            SourceRevision.published_at,
            DevelopmentProposal.decision,
            Job.state,
            DevelopmentRelease.draft_id,
            DevelopmentRelease.started_at,
            _can_prepare().is_(True),
            maintain_column_froms=True,
        )
        .outerjoin(DevelopmentProposal, DevelopmentProposal.source_revision_id == SourceRevision.id)
        .outerjoin(Job, Job.id == DevelopmentProposal.job_id)
        .outerjoin(DevelopmentRelease, DevelopmentRelease.source_revision_id == SourceRevision.id)
    )


async def _development_draft_ids(
    session: AsyncSession, revision_ids: list[UUID]
) -> dict[UUID, list[UUID]]:
    drafts: dict[UUID, list[UUID]] = defaultdict(list)
    rows = await session.execute(
        select(Draft.source_revision_id, Draft.id)
        .where(
            Draft.kind == MaterialKind.DEVELOPMENT,
            Draft.source_revision_id.in_(revision_ids),
            Draft.deleted_at.is_(None),
            Draft.archived_at.is_(None)
            | ~exists().where(
                DevelopmentProposal.source_revision_id == Draft.source_revision_id,
                Job.id == DevelopmentProposal.job_id,
                Job.kind == RESELECT_NEWS_KIND,
            ),
        )
        .order_by(Draft.created_at, Draft.id)
    )
    for revision_id, draft_id in rows:
        if revision_id is not None:
            drafts[revision_id].append(draft_id)
    return drafts


async def _development_item(
    session: AsyncSession,
    principal: Principal,
    row: _DevelopmentRow,
    draft_ids: list[UUID],
    *,
    unreviewed: frozenset[UUID] = frozenset(),
) -> QueueEntry:
    (
        revision_id,
        url,
        source_name,
        published_at,
        decision,
        job,
        released_draft,
        started_at,
        can_prepare,
    ) = row
    draft_id = released_draft or (draft_ids[0] if draft_ids else None)
    if started_at is not None:
        state = QueueState.RELEASE_STARTED
    elif published_at is None:
        state = QueueState.DATE_UNKNOWN
    elif draft_ids:
        for draft_id in draft_ids:
            if draft_id in unreviewed:
                state = QueueState.REVIEW_PENDING
                break
            state = await _review_state(session, principal, draft_id)
            if state is not QueueState.REJECTED:
                break
        else:
            draft_id, state = draft_ids[0], QueueState.REJECTED
    elif decision in FILTERED_DECISIONS:
        state = QueueState.FILTERED_OUT
    elif not can_prepare:
        state = QueueState.NOT_SELECTED
    elif decision == "unavailable" or job is JobState.DEAD_LETTER:
        state = QueueState.PREPARATION_FAILED
    else:
        state = QueueState.PREPARATION_PENDING
    return QueueEntry(
        state, draft_id, revision_id, url, source_name, published_at, started_at=started_at
    )


async def _development_blocker(
    session: AsyncSession, principal: Principal, query: Select[_DevelopmentRow]
) -> QueueEntry | None:
    rows = await session.stream(
        query.where(
            SourceRevision.published_at.is_not(None),
            DevelopmentRelease.source_revision_id.is_(None),
            _can_prepare()
            | exists().where(
                Draft.kind == MaterialKind.DEVELOPMENT,
                Draft.source_revision_id == SourceRevision.id,
            ),
        )
    )
    try:
        async for page in rows.partitions(100):
            drafts = await _development_draft_ids(session, [row[0] for row in page])
            for row in page:
                item = await _development_item(
                    session, principal, row._tuple(), drafts.get(row[0], [])
                )
                if item.state in _WAITING_DEVELOPMENT:
                    return item
    finally:
        await rows.close()
    return None


async def read_development_queue(
    session: AsyncSession, principal: Principal, *, limit: int, offset: int
) -> DevelopmentQueue:
    authorize(principal, Action.PROCESS_INBOX)
    sources = await active_development_sources(session)
    ready = development_history_ready(sources)
    query = _development_rows(sources)
    blocked_by = await _development_blocker(session, principal, query) if ready else None
    rows = (await session.execute(query.limit(limit).offset(offset))).tuples().all()
    drafts = await _development_draft_ids(session, [row[0] for row in rows])
    items = [
        await _development_item(session, principal, row, drafts.get(row[0], [])) for row in rows
    ]
    if blocked_by is None:
        return DevelopmentQueue(ready, None, await _with_queue_titles(session, items))
    blocker, *titled_items = await _with_queue_titles(session, [blocked_by, *items])
    return DevelopmentQueue(ready, blocker, titled_items)


async def _external_item(
    session: AsyncSession,
    principal: Principal,
    draft: Draft,
    source: EditorialSource | None,
    now: datetime,
    started_at: datetime | None,
    requeued_at: datetime | None,
    *,
    unreviewed: frozenset[UUID] = frozenset(),
) -> QueueEntry:
    if draft.source_revision_id is not None and (
        source is None or source.kind is not SourceKind.EXTERNAL or source.url != draft.source_url
    ):
        state = (
            QueueState.RELEASE_STARTED if started_at is not None else QueueState.SOURCE_UNAVAILABLE
        )
        return QueueEntry(state, draft.id, started_at=started_at)

    published_at = draft.published_at
    if source is not None and source.published_at is not None:
        published_at = min(published_at or source.published_at, source.published_at)
    expires_at = external_expires_at(draft.kind, published_at, requeued_at=requeued_at)
    if started_at is not None:
        state = QueueState.RELEASE_STARTED
    elif published_at is None:
        state = QueueState.DATE_UNKNOWN
    elif published_at > now:
        state = QueueState.FUTURE
    elif expires_at is not None and expires_at <= now:
        state = QueueState.EXPIRED
    elif draft.id in unreviewed:
        state = QueueState.REVIEW_PENDING
    else:
        state = await _review_state(session, principal, draft.id)
    return QueueEntry(
        state,
        draft.id,
        draft.source_revision_id,
        draft.source_url,
        draft.source_name,
        published_at,
        expires_at,
        started_at,
    )


type _ExternalRow = tuple[Draft, datetime | None, datetime | None]


def _external_rows() -> Select[_ExternalRow]:
    return (
        select(
            Draft,
            Nullable(ExternalRelease.started_at),
            Nullable(
                func.coalesce(ExternalPublicationPlan.requeued_at, PublicationSchedule.requeued_at)
            ),
        )
        .outerjoin(ExternalRelease, ExternalRelease.draft_id == Draft.id)
        .outerjoin(PublicationSchedule, PublicationSchedule.draft_id == Draft.id)
        .outerjoin(ExternalPublicationPlan, ExternalPublicationPlan.draft_id == Draft.id)
        .where(Draft.kind == MaterialKind.EXTERNAL, Draft.deleted_at.is_(None))
        .order_by(Draft.published_at.asc().nulls_last(), Draft.created_at, Draft.id)
    )


async def _external_items(
    session: AsyncSession,
    principal: Principal,
    rows: list[_ExternalRow],
    now: datetime,
    *,
    unreviewed: frozenset[UUID] = frozenset(),
) -> list[QueueEntry]:
    sources = await editorial_sources_by_id(
        session,
        {draft.source_revision_id for draft, _, _ in rows if draft.source_revision_id is not None},
        now=now,
    )
    return [
        await _external_item(
            session,
            principal,
            draft,
            sources.get(draft.source_revision_id) if draft.source_revision_id is not None else None,
            now,
            started_at,
            requeued_at,
            unreviewed=unreviewed,
        )
        for draft, started_at, requeued_at in rows
    ]


async def count_pending_reviews(
    session: AsyncSession, principal: Principal, now: datetime
) -> tuple[int, int]:
    """Учитывать все черновики на проверке, независимо от страницы очереди."""
    authorize(principal, Action.PROCESS_INBOX)
    authorize(principal, Action.READ_CONTENT)
    active_draft = Draft.deleted_at.is_(None) & Draft.archived_at.is_(None)
    # Для черновиков без решений не нужно читать все переводы и отчёты по одному.
    unreviewed = frozenset(
        await session.scalars(
            select(Draft.id).where(
                active_draft,
                Draft.kind.in_((MaterialKind.DEVELOPMENT, MaterialKind.EXTERNAL)),
                ~exists().where(EditorialReview.draft_id == Draft.id),
            )
        )
    )
    development = _development_rows(await active_development_sources(session)).where(
        DevelopmentRelease.started_at.is_(None),
        SourceRevision.published_at.is_not(None),
        exists().where(
            Draft.kind == MaterialKind.DEVELOPMENT,
            Draft.source_revision_id == SourceRevision.id,
            active_draft,
        ),
    )
    rows = (await session.execute(development)).tuples().all()
    drafts = await _development_draft_ids(session, [row[0] for row in rows])
    waiting = 0
    for row in rows:
        item = await _development_item(
            session, principal, row, drafts.get(row[0], []), unreviewed=unreviewed
        )
        if item.state is QueueState.REVIEW_PENDING:
            waiting += 1

    external = _external_rows().where(ExternalRelease.started_at.is_(None), active_draft)
    items = await _external_items(
        session,
        principal,
        list((await session.execute(external)).tuples()),
        now,
        unreviewed=unreviewed,
    )
    return waiting, sum(item.state is QueueState.REVIEW_PENDING for item in items)


async def read_external_queue(
    session: AsyncSession, principal: Principal, *, limit: int, offset: int
) -> ExternalQueue:
    authorize(principal, Action.PROCESS_INBOX)
    now = utc_now()
    candidates = await list_editorial_sources(
        session, limit=limit, offset=offset, kind=SourceKind.EXTERNAL, with_original=True
    )
    rows = await session.execute(_external_rows().limit(limit).offset(offset))
    items = await _external_items(session, principal, list(rows.tuples()), now)
    titled_items = await _with_queue_titles(session, items)
    return ExternalQueue(await read_external_quota(session, principal), candidates, titled_items)
