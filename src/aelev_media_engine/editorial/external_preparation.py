"""Автоматический комментарий к свежей записи источника и независимая проверка."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.editorial.language_settings import read_language_settings
from aelev_media_engine.editorial.material_probe import detect_material_language
from aelev_media_engine.editorial.model_admission import ModelAdmission, record_model_admission
from aelev_media_engine.editorial.models import Draft, Language, MaterialKind
from aelev_media_engine.editorial.selection import _job_payload
from aelev_media_engine.editorial.selection_models import (
    EditorialCandidateDecision,
    EditorialSelection,
)
from aelev_media_engine.editorial.service import DraftOrigin, ExternalMaterial, create_draft
from aelev_media_engine.editorial.story_quality import MAX_VERSIONS, StoryReview
from aelev_media_engine.editorial_bot.forward_preparation import (
    ForwardCommentProvider,
    ForwardCommentRequest,
    ForwardCommentResult,
)
from aelev_media_engine.jobs import Lease, enqueue, utc_now
from aelev_media_engine.security.access import AuthorizationError, Principal, current_editor
from aelev_media_engine.sources.editorial import _locked_editorial_source
from aelev_media_engine.sources.models import SourceHistory, SourceRevision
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
    version: int = Field(default=1, ge=1, le=MAX_VERSIONS)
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
        idempotency_key=f"{row.revision_id}:{row.policy_version}:{state.stage}:{state.version}",
        payload={"revision_id": str(row.revision_id), "policy_version": row.policy_version},
        now=utc_now(),
    )
    row.preparation_job_id = job.id
    row.progress = state.model_dump(mode="json", exclude_none=True)


async def start_preparation(session: AsyncSession, row: EditorialSelection) -> None:
    await _advance(session, row, _State())


def _finish(row: EditorialSelection, stage: str) -> None:
    # После завершения не храним копию текста в журнале отбора.
    progress = row.progress or {}
    row.progress = {
        "stage": stage,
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
    row = await session.get(EditorialSelection, key)
    if (
        row is None
        or row.topic is None
        or row.preparation_job_id != lease.job_id
        or not row.progress
        or row.progress.get("stage") not in ("author", "review")
        or await session.get(EditorialCandidateDecision, key) is not None
        or await session.scalar(
            select(Draft.id).where(Draft.source_revision_id == revision).limit(1)
        )
    ):
        return None
    state = _State.model_validate(row.progress)
    record = await session.get_one(SourceRevision, revision)
    if not record.text:
        return None
    actor_id = await session.scalar(
        select(SourceHistory.actor_id)
        .where(SourceHistory.source_id == record.source_id, SourceHistory.action == "enabled")
        .order_by(SourceHistory.version.desc())
        .limit(1)
    )
    if actor_id is None:
        return None
    try:
        editor = await current_editor(session, actor_id)
    except AuthorizationError:
        return None
    profile = await read_language_settings(session, lock=True)
    detected = detect_material_language(record.text)
    language = next(
        (lang for lang in profile.languages if detected and lang.base == detected.base),
        profile.primary_language,
    )
    if state.language is not None and state.language != language.value:
        return None
    request = ForwardCommentRequest(
        language=language,
        source_url=source.url,
        title=record.title,
        text=record.text[:12_000],
        editorial_reason=row.reason,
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
            comment = await provider.propose_forward_comment(request, admit)
        else:
            assert state.title and state.text
            review = await provider.review_external_comment(request, state.title, state.text, admit)
            if review:
                review.check(())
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
                    _finish(row, "insufficient_evidence")
                    return
                await _advance(
                    session,
                    row,
                    _State(
                        stage="review",
                        version=state.version,
                        language=request.language.value,
                        title=comment.title,
                        text=comment.text,
                        scores=state.scores,
                    ),
                )
                return
            if not review:
                _finish(row, "unavailable")
                return
            scores = [*state.scores, review.score]
            if not review.accepted and state.version < MAX_VERSIONS:
                await _advance(
                    session,
                    row,
                    _State(
                        version=state.version + 1,
                        language=request.language.value,
                        feedback=review.feedback,
                        scores=scores,
                    ),
                )
                return
            if review.accepted:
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
                        material=ExternalMaterial(language=detect_material_language(request.text)),
                    ),
                    request_id=current.job_id,
                    image_storage=image_storage,
                    _working_languages=original.languages,
                    _material_verified=True,
                    _preparation_job_id=current.job_id,
                )
                row.draft_id = draft.id
            row.progress = {
                "stage": "draft_created" if review.accepted else "quality_rejected",
                "scores": scores,
                "version": state.version,
            }

        return apply

    return PreparedHandler(prepare, wait_for_result=True)
