"""Автоматический комментарий к свежей записи источника и независимая проверка."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.forward_model_policy import linked_article_source_policy
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.editorial.language_settings import read_language_settings
from aelev_media_engine.editorial.material_probe import detect_material_language
from aelev_media_engine.editorial.model_admission import ModelAdmission, record_model_admission
from aelev_media_engine.editorial.models import Draft, DraftRevision, Language, MaterialKind
from aelev_media_engine.editorial.selection import _job_payload
from aelev_media_engine.editorial.selection_models import (
    EditorialCandidateDecision,
    EditorialSelection,
)
from aelev_media_engine.editorial.service import DraftOrigin, ExternalMaterial, create_draft
from aelev_media_engine.editorial.story_quality import MAX_VERSIONS, RelatedStory, StoryReview
from aelev_media_engine.editorial.translation_jobs import enqueue_translations
from aelev_media_engine.editorial_bot.forward_preparation import (
    ForwardCommentProvider,
    ForwardCommentRequest,
    ForwardCommentResult,
    InvalidComment,
)
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import Lease, enqueue, utc_now
from aelev_media_engine.security.access import AuthorizationError, Principal, current_editor
from aelev_media_engine.sources.editorial import (
    _locked_editorial_source,
    eligible_selection_revisions,
)
from aelev_media_engine.sources.models import SourceRevision
from aelev_media_engine.sources.schemas import SourceKind, SourceOperation
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
)
from aelev_media_engine.worker import Handler, PreparedHandler

EXTERNAL_PREPARATION_KIND = "editorial.external_preparation"


class ExternalPreparationProvider(ForwardCommentProvider, Protocol):
    async def review_external_comment(
        self, request: ForwardCommentRequest, title: str, text: str, admit: ModelAdmission
    ) -> StoryReview | None: ...


class _State(BaseModel):
    stage: Literal["author", "review"] = "author"
    version: int = Field(default=1, ge=1)
    identity: str | None = None
    article_title: str | None = None
    article_url: str | None = None
    article_text: str | None = None
    brief: str | None = None
    brief_start: int | None = None
    title: str | None = None
    text: str | None = None
    feedback: str | None = None
    language: str | None = None
    scores: list[float] = Field(default_factory=list)


@dataclass(frozen=True)
class _Input:
    editor: Principal
    request: ForwardCommentRequest
    state: _State
    deadline: datetime
    languages: tuple[Language, ...]


async def _advance(session: AsyncSession, row: EditorialSelection, state: _State) -> None:
    job = await enqueue(
        session,
        kind=EXTERNAL_PREPARATION_KIND,
        idempotency_key=f"original:{row.revision_id}:{row.policy_version}:{state.stage}:{state.version}",
        payload={"revision_id": str(row.revision_id), "policy_version": row.policy_version},
        now=utc_now(),
    )
    row.preparation_job_id = job.id
    row.progress = state.model_dump(mode="json", exclude_none=True)


async def start_preparation(
    session: AsyncSession, row: EditorialSelection, *, brief: str | None = None
) -> None:
    previous = row.progress or {}
    if brief and str(previous.get("brief", "")).strip().casefold() == brief.strip().casefold():
        raise SourceConflict("Укажите новый замысел для следующей версии.")
    state = _State.model_validate({**previous, "stage": "author", "brief": brief})
    if brief:
        state.version += 1
        state.brief_start = state.version
        state.text = state.title = None
    await _advance(session, row, state)


async def _revise(
    session: AsyncSession,
    row: EditorialSelection,
    state: _State,
    feedback: str,
    *,
    duplicate: bool = False,
) -> None:
    state.feedback = feedback
    last_version = state.brief_start + MAX_VERSIONS - 1 if state.brief_start else 2 * MAX_VERSIONS
    if duplicate or state.version >= last_version:
        row.progress = {**state.model_dump(mode="json", exclude_none=True), "stage": "needs_editor"}
        return
    state.stage = "author"
    state.version += 1
    if state.version == MAX_VERSIONS + 1 and not state.brief:
        state.title = state.text = None
    await _advance(session, row, state)


def _strategy(state: _State) -> str:
    if state.brief:
        return "Use the new editorial angle. Build a new argument from the evidence."
    if state.version > MAX_VERSIONS:
        return (
            "Change the approach. Start with a constraint or counterexample in the source. "
            "Build a new argument around a decision the reader must make. "
            "Explain the cause, consequence and a practical check. "
            "Use only claims the source supports."
        )
    return "Start with the key finding. Explain what changed and why it matters to the reader."


async def _related(session: AsyncSession, lease: Lease) -> tuple[RelatedStory, ...]:
    # Сравниваем только уже согласованные материалы из действующих источников.
    allowed = eligible_selection_revisions(utc_now()).subquery()
    rows = await session.execute(
        select(DraftRevision.title, DraftRevision.text)
        .join(Draft, Draft.id == DraftRevision.draft_id)
        .join(EditorialSelection, EditorialSelection.draft_id == Draft.id)
        .join(EditorialCandidateDecision)
        .join(
            allowed,
            (allowed.c.id == EditorialSelection.revision_id)
            & (allowed.c.policy_version == EditorialSelection.policy_version),
        )
        .where(
            EditorialCandidateDecision.decision == "accepted",
            DraftRevision.language == Draft.language,
            DraftRevision.number == 1,
            Draft.deleted_at.is_(None),
            DraftRevision.created_at
            <= select(Job.created_at).where(Job.id == lease.job_id).scalar_subquery(),
        )
        .order_by(DraftRevision.created_at.desc())
        .limit(12)
    )
    return tuple(RelatedStory(title=title or "", summary=text[:600]) for title, text in rows)


def _finish(row: EditorialSelection, stage: str) -> None:
    # После завершения не храним копию текста в журнале отбора.
    progress = row.progress or {}
    row.progress = {
        "stage": stage,
        "identity": progress.get("identity"),
        "version": progress.get("version"),
        "scores": progress.get("scores", []),
    }


async def _input(session: AsyncSession, lease: Lease) -> _Input | None:
    revision, policy = _job_payload(lease)
    try:
        access = await _locked_editorial_source(
            session, revision, operations=(SourceOperation.STORE, SourceOperation.MODEL)
        )
    except (SourceNotFound, SourceConflict, SourcePermissionDenied):
        return None
    source = access.source
    if (
        access.policy_version != policy
        or source.kind != SourceKind.EXTERNAL
        or not source.expires_at
        or not source.published_at
        or source.published_at > utc_now()
    ):
        return None
    key = (revision, policy)
    consent = await session.get(EditorialCandidateDecision, key)
    row = await session.get(EditorialSelection, key)
    if (
        row is None
        or row.topic is None
        or row.preparation_job_id != lease.job_id
        or not row.progress
        or row.progress.get("stage") not in ("author", "review")
        or consent is None
        or consent.decision != "accepted"
        or not await session.scalar(
            eligible_selection_revisions(utc_now()).where(SourceRevision.id == revision)
        )
        or await session.scalar(
            select(Draft.id).where(Draft.source_revision_id == revision).limit(1)
        )
    ):
        return None
    state = _State.model_validate(row.progress)
    record = await session.get_one(SourceRevision, revision)
    body = state.article_text or record.text or record.title
    if not body or (
        state.article_url and await linked_article_source_policy(session, state.article_url) is None
    ):
        return None
    try:
        editor = await current_editor(session, consent.editor_id)
    except AuthorizationError:
        return None
    profile = await read_language_settings(session, lock=True)
    detected = detect_material_language(body)
    language = next(
        (lang for lang in profile.languages if detected and lang.base == detected.base),
        profile.primary_language,
    )
    if state.language is not None and state.language != language.value:
        return None
    request = ForwardCommentRequest(
        language=language,
        source_url=source.url,
        title=state.article_title or record.title,
        text=body[:12_000],
        article_url=state.article_url,
        telegram_text=record.text if state.article_url else None,
        editorial_reason=state.brief or row.reason,
        strategy=_strategy(state),
        previous_comment=state.text if state.stage == "author" else None,
        related=await _related(session, lease) if state.stage == "review" else (),
        feedback=state.feedback,
    )
    deadline = min(source.expires_at, access.credential_expires_at or source.expires_at)
    return _Input(editor, request, state, deadline, profile.languages)


async def _unavailable(session: AsyncSession, lease: Lease) -> None:
    row = await session.get(EditorialSelection, _job_payload(lease), with_for_update=True)
    if row and row.preparation_job_id == lease.job_id and row.draft_id is None:
        _finish(row, "unavailable")


def build_external_preparation_handler(
    provider: ExternalPreparationProvider, *, image_storage: ImageStorage | None = None
) -> PreparedHandler:
    async def prepare(sessions: async_sessionmaker[AsyncSession], lease: Lease) -> Handler:
        async with sessions.begin() as session:
            original = await _input(session, lease)
        if original is None:
            return _unavailable
        state, request = original.state, original.request
        admitted = False

        async def admit() -> bool:
            nonlocal admitted
            async with sessions.begin() as session:
                if await _input(session, lease) != original:
                    return False
                admitted = await record_model_admission(
                    session,
                    lease,
                    action="external_preparation.model_admitted",
                    expires_at=original.deadline,
                )
                return admitted

        comment: ForwardCommentResult | None = None
        review: StoryReview | None = None
        if state.stage == "author":
            problem = "Подтвердите вывод дословной цитатой. Ограничьте вывод фактами из неё."
            try:
                comment = await provider.propose_forward_comment(request, admit)
            except InvalidComment as exc:
                problem = str(exc)
        else:
            assert state.title and state.text
            review = await provider.review_external_comment(request, state.title, state.text, admit)
            if review:
                review.check(request.related)
        if not admitted:
            return _unavailable

        async def apply(session: AsyncSession, current: Lease) -> None:
            if await _input(session, current) != original:
                await _unavailable(session, current)
                return
            key = _job_payload(current)
            row = await session.get_one(EditorialSelection, key, with_for_update=True)
            if state.stage == "author":
                if (
                    not comment
                    or not comment.evidence_excerpt
                    or comment.evidence_excerpt not in request.text
                ):
                    await _revise(session, row, state, problem)
                    return
                state.stage = "review"
                state.language = request.language.value
                state.title = comment.title
                state.text = comment.text
                await _advance(session, row, state)
                return
            if not review:
                _finish(row, "unavailable")
                return
            state.scores.append(review.score)
            if not review.accepted:
                await _revise(
                    session, row, state, review.feedback, duplicate=review.duplicate_of is not None
                )
                return
            assert state.title and state.text
            draft = await create_draft(
                session,
                original.editor,
                language=request.language,
                title=state.title,
                text=state.text,
                origin=DraftOrigin(
                    kind=MaterialKind.EXTERNAL,
                    source_revision_id=key[0],
                    attribution="link",
                    material=ExternalMaterial(
                        article_url=request.article_url,
                        language=detect_material_language(request.text),
                    ),
                ),
                request_id=current.job_id,
                image_storage=image_storage,
                _working_languages=original.languages,
                _material_verified=True,
                _preparation_job_id=current.job_id,
            )
            row.draft_id = draft.id
            _finish(row, "draft_created")
            row.progress = {**(row.progress or {}), "scores": state.scores}
            revision = await session.scalar(
                select(DraftRevision).where(DraftRevision.draft_id == draft.id)
            )
            assert revision is not None
            await enqueue_translations(
                session, draft, revision, [revision], approval_id=key[0], now=utc_now()
            )

        return apply

    return PreparedHandler(prepare, wait_for_result=True)
