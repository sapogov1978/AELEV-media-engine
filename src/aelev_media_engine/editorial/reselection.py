"""Постановка и обработка повторного отбора по явному списку ревизий."""

import asyncio
from contextlib import nullcontext
from datetime import timedelta
from uuid import UUID, uuid4, uuid5

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.development_news import (
    RESELECT_NEWS_KIND,
    Decision,
    DevelopmentProposal,
)
from aelev_media_engine.editorial.language_settings import read_language_settings
from aelev_media_engine.editorial.models import Draft, DraftImage, DraftRevision
from aelev_media_engine.editorial.review import decide_review, get_review
from aelev_media_engine.editorial.review_models import EditorialReview, ReviewDecision
from aelev_media_engine.editorial.service import DraftConflict
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import enqueue, utc_now
from aelev_media_engine.publication.models import DevelopmentRelease, PublicationApproval
from aelev_media_engine.security.access import Action, Principal, authorize, record_audit
from aelev_media_engine.sources.models import Source, SourceHistory, SourceRevision
from aelev_media_engine.sources.service import (
    active_development_sources,
    current_development_revisions,
    lock_development_selection,
)
from aelev_media_engine.worker import Clock, JobHandler, run_batch


async def reselect_news(
    session: AsyncSession,
    principal: Principal,
    revisions: set[UUID],
    *,
    batch_id: UUID,
) -> int:
    """Поставить записи в очередь один раз. Сохранить прежние автоматические тексты в архиве."""
    authorize(principal, Action.MANAGE_SETTINGS)
    authorize(principal, Action.APPROVE_PUBLICATION)
    authorize(principal, Action.PROCESS_INBOX)
    if not revisions:
        raise ValueError("Укажите записи для повторного отбора")
    await lock_development_selection(session)
    sources = await active_development_sources(session, write_lock=True)
    requests = {rid: uuid5(batch_id, str(rid)) for rid in revisions}
    existing = set(
        await session.scalars(
            select(Job.idempotency_key).where(
                Job.kind == RESELECT_NEWS_KIND,
                Job.idempotency_key.in_([str(key) for key in requests.values()]),
            )
        )
    )
    if len(existing) == len(revisions):
        return 0
    if existing:
        raise DraftConflict("Часть записей уже поступила на повторный отбор")
    operations = ["model", "store"]
    eligible = list(
        await session.scalars(
            current_development_revisions(sources).where(
                SourceRevision.id.in_(revisions),
                SourceRevision.published_at.is_not(None),
                SourceRevision.prepared_at.is_not(None),
                SourceRevision.text.is_not(None),
                Source.permissions.contains(operations),
                SourceHistory.settings["permissions"].contains(operations),
                ~select(DevelopmentRelease.source_revision_id)
                .where(DevelopmentRelease.source_revision_id == SourceRevision.id)
                .exists(),
            )
        )
    )
    if len(eligible) != len(revisions):
        raise DraftConflict("Состав ченджлогов, состояние выпуска или разрешения изменились")
    rows = await session.execute(
        select(DevelopmentProposal, Job)
        .join(Job, Job.id == DevelopmentProposal.job_id)
        .where(DevelopmentProposal.source_revision_id.in_(revisions))
        .with_for_update()
    )
    previous = {p.source_revision_id: (p, job) for p, job in rows}
    if any(j.state in (JobState.QUEUED, JobState.RUNNING) for _, j in previous.values()):
        raise DraftConflict("Дождитесь завершения текущей оценки")
    drafts = list(
        await session.scalars(
            select(Draft)
            .where(Draft.source_revision_id.in_(revisions), Draft.archived_at.is_(None))
            .order_by(Draft.id)
            .with_for_update()
        )
    )
    ids = [d.id for d in drafts]
    if ids and (
        await session.scalar(select(EditorialReview.id).where(EditorialReview.draft_id.in_(ids)))
        or await session.scalar(
            select(PublicationApproval.id).where(PublicationApproval.draft_id.in_(ids))
        )
        or await session.scalar(
            select(DraftRevision.id).where(
                DraftRevision.draft_id.in_(ids), DraftRevision.number > 1
            )
        )
    ):
        raise DraftConflict("В списке есть пост с правками или решением редактора")
    # Смена общей обложки увеличивает версию каждого черновика без правки редактора.
    covers = dict(
        (
            await session.execute(
                select(DraftImage.draft_id, func.count())
                .where(DraftImage.draft_id.in_(ids), DraftImage.shared_cover)
                .group_by(DraftImage.draft_id)
            )
        )
        .tuples()
        .all()
    )
    for draft in drafts:
        assert draft.source_revision_id is not None
        pair = previous.get(draft.source_revision_id)
        if (
            not pair
            or not pair[0].automatic
            or pair[0].draft_id != draft.id
            or (
                draft.request_id != pair[0].id
                and str(draft.request_id) != pair[1].payload.get("request_id")
            )
            or draft.version != 1 + covers.get(draft.id, 0)
            or draft.deleted_at
            or draft.editor_requested_at
        ):
            raise DraftConflict("Архивировать можно только неизменённый автоматический черновик")
        review = await get_review(session, principal, draft.id)
        await decide_review(
            session,
            principal,
            draft.id,
            expected_version=draft.version,
            expected_review_token=review.review_token,
            decision=ReviewDecision.REJECTED,
            archive=True,
            reason="Повторный отбор новостей из ченджлогов.",
        )
    profile = await read_language_settings(session)
    for revision in eligible:
        if revision.id in previous:
            proposal = previous[revision.id][0]
        else:
            proposal = DevelopmentProposal(
                id=uuid4(),
                source_revision_id=revision.id,
                source_date=revision.published_at,
                source_url=revision.url,
            )
            session.add(proposal)
        request_id = str(requests[revision.id])
        with session.no_autoflush:
            job = await enqueue(
                session,
                kind=RESELECT_NEWS_KIND,
                idempotency_key=request_id,
                payload={"proposal_id": str(proposal.id), "request_id": request_id},
                now=utc_now(),
            )
        proposal.job_id = job.id
        proposal.actor_id = principal.actor_id
        proposal.language = profile.primary_language
        proposal.working_languages = list(profile.languages)
        proposal.automatic = True
        proposal.decision = proposal.editor_action = proposal.editor_reason = None
        proposal.draft_id = proposal.merge_draft_id = None
        proposal.quote_start = proposal.quote_length = None
        proposal.progress = None
        proposal.policy_version = proposal.evidence_digest = None
    record_audit(
        session,
        actor_id=principal.actor_id,
        subject_id=batch_id,
        action="development.reselected",
        now=utc_now(),
    )
    await session.flush()
    return len(eligible)


async def run_reselection_revision(
    sessions: async_sessionmaker[AsyncSession],
    handler: JobHandler,
    revision_id: UUID,
    *,
    batch_id: UUID,
    review_lock: asyncio.Lock | None = None,
    clock: Clock = utc_now,
) -> Decision | None:
    """Довести одну запись существующего запуска до решения. При исчерпании попыток вернуть None."""
    request_id = str(uuid5(batch_id, str(revision_id)))
    current = (
        select(DevelopmentProposal.decision, Job)
        .join(Job, Job.id == DevelopmentProposal.job_id)
        .where(
            DevelopmentProposal.source_revision_id == revision_id,
            Job.kind == RESELECT_NEWS_KIND,
            Job.payload["request_id"].as_string() == request_id,
        )
    )
    while True:
        async with sessions() as session:
            row = (await session.execute(current)).tuples().one_or_none()
        if row is None:
            raise DraftConflict("Запись не относится к этому запуску повторного отбора")
        decision, job = row
        if decision is not None or job.state == JobState.DEAD_LETTER:
            return decision
        if job.state == JobState.SUCCEEDED:
            raise DraftConflict("Нет решения или следующего задания повторного отбора")

        # Состояние running сохраняется после потери аренды. Только claim_next
        # под блокировкой определяет, можно ли начать следующую попытку.
        lock = review_lock if job.idempotency_key.startswith("review:") else None
        async with lock or nullcontext():
            result = await run_batch(
                sessions,
                {RESELECT_NEWS_KIND: handler},
                job_ids=[job.id],
                max_jobs=1,
                max_seconds=60,
                lease_for=timedelta(seconds=120),
                clock=clock,
            )
        if not result.claimed and not result.exhausted:
            # Другой обработчик занят этой записью или ещё не наступил срок повтора.
            await asyncio.sleep(4)
