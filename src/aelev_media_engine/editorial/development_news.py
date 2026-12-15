import re
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Literal, Protocol, Self
from uuid import UUID, uuid4

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    func,
    literal,
    select,
    text,
    tuple_,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base
from aelev_media_engine.editorial.language_settings import read_language_settings
from aelev_media_engine.editorial.language_tags import LANGUAGE_LENGTH
from aelev_media_engine.editorial.model_admission import ModelAdmission, record_model_admission
from aelev_media_engine.editorial.models import Draft, Language, MaterialKind
from aelev_media_engine.editorial.review_models import EditorialReview
from aelev_media_engine.editorial.service import (
    MAX_DRAFT_TEXT,
    MAX_DRAFT_TITLE,
    MAX_READER_IMPACT,
    DraftOrigin,
    compose_draft_text,
    create_draft,
)
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import Lease, enqueue, utc_now
from aelev_media_engine.publication.development_length import (
    DevelopmentLength,
    current_development_length,
)
from aelev_media_engine.security.access import (
    Action,
    AuthorizationError,
    Principal,
    authorize,
    principal_for_actor,
)
from aelev_media_engine.security.models import Actor
from aelev_media_engine.sources.editorial import (
    EditorialSourceAccess,
    get_editorial_source_for_model,
)
from aelev_media_engine.sources.models import Source, SourceHistory, SourceRevision
from aelev_media_engine.sources.schemas import SourceKind, SourceOperation
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
    active_development_sources,
    current_development_revisions,
    require_source_permission,
)
from aelev_media_engine.worker import (
    Handler,
    InvalidJobPayload,
    LostLease,
    PreparedHandler,
    RetryJob,
)

DEVELOPMENT_NEWS_KIND = "editorial.development_news"
RESELECT_NEWS_KIND = "editorial.reselect_development_news"
_MODEL_ADMISSION_ACTION = "development_news.model_admitted"
_SENTENCE_BREAK = re.compile(r"""[.!?…]+[»”'"]?(?=\s|$)|\n+""")
type EditorialAction = Literal["PUBLISH", "MERGE", "DIGEST", "SKIP"]
FILTERED_DECISIONS = ("technical_only", "unconfirmed_impact", "merge", "digest", "skip")
CONTEXT_SIZE = 8
CONTEXT_LENGTH = 480
type Assessment = Literal["significant", "unconfirmed_impact"]
type Decision = Literal[
    "draft_created",
    "merge",
    "digest",
    "skip",
    "technical_only",
    "unconfirmed_impact",
    "unavailable",
    "already_prepared",
]


class DevelopmentProposal(Base):
    __tablename__ = "editorial_development_proposals"
    __table_args__ = (
        CheckConstraint(
            "decision IN ('draft_created', 'technical_only', 'unconfirmed_impact', "
            "'unavailable', 'already_prepared', 'merge', 'digest', 'skip')",
            name="ck_development_proposals_decision",
        ),
        CheckConstraint(
            "(editor_action IS NULL AND editor_reason IS NULL AND merge_draft_id IS NULL "
            "AND quote_start IS NULL AND quote_length IS NULL "
            "AND (decision IS NULL OR decision NOT IN ('merge', 'digest', 'skip'))) OR "
            "(editor_action IS NOT NULL AND editor_reason IS NOT NULL AND "
            "((editor_action = 'PUBLISH' AND merge_draft_id IS NULL AND "
            "quote_start IS NOT NULL AND quote_start >= 0 AND quote_length IS NOT NULL "
            "AND quote_length BETWEEN 12 AND 2000 AND "
            "(decision IS NULL OR decision NOT IN ('merge', 'digest', 'skip'))) OR "
            "(editor_action IN ('MERGE', 'DIGEST', 'SKIP') AND decision IS NOT NULL AND "
            "decision = lower(editor_action) AND quote_start IS NULL AND quote_length IS NULL "
            "AND (editor_action = 'MERGE') = (merge_draft_id IS NOT NULL))))",
            name="ck_development_proposals_editor",
        ),
        CheckConstraint(
            "COALESCE(decision IN ('draft_created', 'already_prepared'), FALSE) = "
            "(draft_id IS NOT NULL) AND COALESCE(decision = 'draft_created', FALSE) = "
            "(evidence_digest IS NOT NULL)",
            name="ck_development_proposals_evidence",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    source_revision_id: Mapped[UUID] = mapped_column(ForeignKey("source_revisions.id"), unique=True)
    source_url: Mapped[str] = mapped_column(String(2048))
    source_date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"))
    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id"), unique=True)
    language: Mapped[str] = mapped_column(String(LANGUAGE_LENGTH))
    working_languages: Mapped[list[str]] = mapped_column(
        ARRAY(String(LANGUAGE_LENGTH)), server_default=text("'{ru,sr-Latn,en}'")
    )
    automatic: Mapped[bool]
    decision: Mapped[Decision | None] = mapped_column(String(20))
    editor_action: Mapped[EditorialAction | None] = mapped_column(String(7))
    editor_reason: Mapped[str | None] = mapped_column(String(600))
    merge_draft_id: Mapped[UUID | None] = mapped_column(ForeignKey("editorial_drafts.id"))
    quote_start: Mapped[int | None]
    quote_length: Mapped[int | None]
    policy_version: Mapped[int | None]
    evidence_digest: Mapped[str | None] = mapped_column(String(64))
    draft_id: Mapped[UUID | None] = mapped_column(ForeignKey("editorial_drafts.id"))


@dataclass(frozen=True, slots=True)
class PriorChange:
    date: str
    excerpt: str = field(repr=False)
    draft_id: UUID | None


@dataclass(frozen=True, slots=True)
class DevelopmentSelectionRequest:
    language: Language
    url: str
    source_date: datetime
    text: str = field(repr=False)
    previous: tuple[PriorChange, ...] = field(repr=False)
    prompt_version: Literal["editor-v3"] = "editor-v3"


@dataclass(frozen=True, slots=True)
class DevelopmentNewsRequest:
    language: Language
    url: str
    source_date: datetime
    text: str = field(repr=False)
    reason: str = field(repr=False)
    excerpt: str = field(repr=False)
    length: DevelopmentLength | None = None
    schema_version: Literal[5] = 5
    prompt_version: Literal["writer-v5"] = "writer-v5"


def _valid_text(value: str) -> str:
    if "\x00" in value or not any(character.isalnum() for character in value):
        raise ValueError("Требуется содержательный текст")
    try:
        value.encode()
    except UnicodeError:
        raise ValueError("Текст должен быть в UTF-8") from None
    return value


def _single_line(value: str) -> str:
    if len(value.splitlines()) != 1 or ";" in value:
        raise ValueError("Ожидается одна строка без точки с запятой")
    return _valid_text(value)


type NewsTitle = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_DRAFT_TITLE),
    AfterValidator(_single_line),
]
type NewsText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_DRAFT_TEXT),
    AfterValidator(_single_line),
]
type ChangelogQuote = Annotated[
    str, StringConstraints(min_length=12, max_length=2000), AfterValidator(_valid_text)
]


class _DevelopmentResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


class DevelopmentSelection(_DevelopmentResponse):
    action: EditorialAction
    reason: Annotated[
        str, StringConstraints(min_length=1, max_length=600), AfterValidator(_valid_text)
    ]
    evidence_excerpt: ChangelogQuote | None
    merge_with: Annotated[int, Field(ge=1, le=CONTEXT_SIZE)] | None

    def check(self, request: DevelopmentSelectionRequest) -> UUID | None:
        if self.action == "SKIP":
            if self.evidence_excerpt is not None:
                raise ValueError("Для пропуска цитата не нужна")
        elif self.evidence_excerpt is None or self.evidence_excerpt not in request.text:
            raise ValueError("Нужна точная цитата из текущей записи")
        if self.action == "MERGE":
            if self.merge_with is None or self.merge_with > len(request.previous):
                raise ValueError("Укажите материал из истории")
            draft_id = request.previous[self.merge_with - 1].draft_id
            if draft_id is None:
                raise ValueError("У этой записи нет доступного черновика")
            return draft_id
        if self.merge_with is not None:
            raise ValueError("Связь с черновиком допустима только для MERGE")
        return None


class DevelopmentStory(_DevelopmentResponse):
    cause_excerpt: ChangelogQuote
    solution_excerpt: ChangelogQuote
    gain_excerpt: ChangelogQuote
    title: NewsTitle
    goal: NewsText
    problem: NewsText
    cause: NewsText
    solution: NewsText
    current_behavior: NewsText
    project_gain: NewsText
    advice_reason: NewsText
    advice: NewsText

    @property
    def text(self) -> str:
        return "\n\n".join(
            (
                f"{self.goal} {self.problem} {self.cause}",
                self.solution,
                f"{self.current_behavior} {self.project_gain}",
            )
        )

    @property
    def reader_impact(self) -> str:
        return f"{self.advice_reason} {self.advice}"

    @property
    def full_text(self) -> str:
        return compose_draft_text(self.text, self.reader_impact)


class DevelopmentNewsResult(_DevelopmentResponse):
    language: Language
    assessment: Assessment
    evidence_excerpt: ChangelogQuote | None
    story: DevelopmentStory | None

    @model_validator(mode="after")
    def validate_assessment(self) -> Self:
        if self.assessment != "significant":
            if self.story is not None or self.evidence_excerpt is not None:
                raise ValueError("Пропущенное изменение не формирует новость")
            return self
        story = self.story
        if story is None or self.evidence_excerpt is None:
            raise ValueError("Для новости требуются все части рассказа и цитата")
        if (
            len(story.reader_impact) > MAX_READER_IMPACT
            or len(story.text) + 2 + len(story.reader_impact) > MAX_DRAFT_TEXT
        ):
            raise ValueError("Превышена длина новости или вывода")
        full_text = story.full_text
        if len(full_text.split("\n\n")) != 4:
            raise ValueError("В новости нужны четыре отдельных абзаца")
        seen: set[str] = set()
        for part in (story.title, full_text):
            for sentence in _SENTENCE_BREAK.split(part):
                words = sentence.casefold().split()
                if not words:
                    continue
                if self.language.base == "ru" and len(words) > 20:
                    raise ValueError("Предложение в новости должно содержать не более 20 слов")
                key = " ".join(words)
                if key in seen:
                    raise ValueError("Автор повторил предложение в новости")
                seen.add(key)
        return self

    def check(self, request: DevelopmentNewsRequest) -> None:
        if self.language != request.language:
            raise ValueError("Автор сменил язык новости")
        story = self.story
        if story is None:
            return
        if self.evidence_excerpt != request.excerpt or any(
            quote not in request.text
            for quote in (request.excerpt, story.cause_excerpt, story.solution_excerpt)
        ):
            raise ValueError("Цитаты автора не совпадают с записью ченджлога")
        if story.gain_excerpt not in request.excerpt:
            raise ValueError("Цитата о пользе для проекта должна входить в отрывок редактора")
        if request.length is not None:
            request.length.check(self.language, request.url, story.title, story.full_text)


class DevelopmentNewsProvider(Protocol):
    async def select_development_news(
        self, request: DevelopmentSelectionRequest, admit: ModelAdmission
    ) -> DevelopmentSelection | None: ...

    async def propose_development_news(
        self, request: DevelopmentNewsRequest, admit: ModelAdmission
    ) -> DevelopmentNewsResult | None: ...


@dataclass(frozen=True, slots=True)
class _ModelInput:
    access: EditorialSourceAccess
    text: str = field(repr=False)


async def _model_input(session: AsyncSession, revision_id: UUID) -> _ModelInput:
    access = await get_editorial_source_for_model(session, revision_id)
    if access.source.kind != SourceKind.DEVELOPMENT or access.source.published_at is None:
        raise SourceConflict("Для новости нужна датированная ревизия публичного ченджлога")
    source_id = await session.scalar(
        select(SourceRevision.source_id).where(SourceRevision.id == revision_id)
    )
    if source_id is None:
        raise SourceNotFound("Ревизия источника не найдена")
    await require_source_permission(
        session,
        source_id,
        SourceOperation.STORE,
        source_revision_id=revision_id,
        expected_version=access.policy_version,
    )
    body = await session.scalar(select(SourceRevision.text).where(SourceRevision.id == revision_id))
    if not body:
        raise SourceConflict("Текст этой ревизии не сохранён")
    return _ModelInput(access, body)


async def _previous_changes(session: AsyncSession, revision_id: UUID) -> tuple[PriorChange, ...]:
    revision = await session.get_one(SourceRevision, revision_id)
    source = await session.get_one(Source, revision.source_id)
    # Разрешения действующего источника уже проверены в _model_input.
    draft = (
        select(Draft.id)
        .where(
            Draft.source_revision_id == SourceRevision.id,
            Draft.kind == MaterialKind.DEVELOPMENT,
            Draft.archived_at.is_(None),
            Draft.deleted_at.is_(None),
            ~select(EditorialReview.id).where(EditorialReview.draft_id == Draft.id).exists(),
        )
        .order_by(Draft.created_at, Draft.id)
        .limit(1)
        .scalar_subquery()
    )
    order = (SourceRevision.published_at, SourceRevision.external_id, SourceRevision.id)
    changes = await session.execute(
        current_development_revisions([source])
        .outerjoin(DevelopmentProposal, DevelopmentProposal.source_revision_id == SourceRevision.id)
        .with_only_columns(
            SourceRevision.published_at,
            func.substr(
                SourceRevision.text,
                func.coalesce(DevelopmentProposal.quote_start, 0) + 1,
                CONTEXT_LENGTH,
            ),
            draft,
        )
        .where(
            SourceRevision.source_external_id == source.external_id,
            SourceRevision.prepared_at.is_not(None),
            SourceRevision.text.is_not(None),
            SourceHistory.settings["permissions"].contains(
                [SourceOperation.MODEL.value, SourceOperation.STORE.value]
            ),
            tuple_(*order)
            < tuple_(
                literal(revision.published_at), literal(revision.external_id), literal(revision.id)
            ),
        )
        .order_by(None)
        .order_by(*(column.desc() for column in order))
        .limit(CONTEXT_SIZE)
    )
    return tuple(
        PriorChange(date.date().isoformat(), body, target) for date, body, target in changes
    )


async def _current_editor(session: AsyncSession, actor_id: UUID) -> Principal:
    actor = await session.scalar(
        select(Actor)
        .where(Actor.id == actor_id, Actor.enabled.is_(True))
        .with_for_update(read=True)
    )
    if actor is None:
        raise AuthorizationError("Ответственный редактор недоступен")
    principal = await principal_for_actor(session, actor)
    authorize(principal, Action.PROCESS_INBOX)
    return principal


async def _queue_proposal(
    session: AsyncSession,
    evidence: _ModelInput,
    principal: Principal,
    language: Language | None,
    *,
    automatic: bool,
) -> DevelopmentProposal:
    source = evidence.access.source
    existing = await session.scalar(
        select(DevelopmentProposal).where(DevelopmentProposal.source_revision_id == source.id)
    )
    if existing is not None:
        return existing
    if source.published_at is None:
        raise SourceConflict("Для новости требуется дата изменения")
    profile = await read_language_settings(session)
    language = language or profile.primary_language
    if language not in profile.languages:
        raise SourceConflict("Добавьте язык новости в настройки редакции")
    proposal_id = uuid4()
    job = await enqueue(
        session,
        kind=DEVELOPMENT_NEWS_KIND,
        idempotency_key=str(source.id),
        payload={"proposal_id": str(proposal_id)},
        now=utc_now(),
    )
    proposal = DevelopmentProposal(
        id=proposal_id,
        source_revision_id=source.id,
        source_url=source.url,
        source_date=source.published_at,
        actor_id=principal.actor_id,
        job_id=job.id,
        language=language,
        working_languages=list(profile.languages),
        automatic=automatic,
    )
    session.add(proposal)
    await session.flush()
    return proposal


async def queue_development_proposal(
    session: AsyncSession, principal: Principal, revision_id: UUID, language: Language | None
) -> DevelopmentProposal:
    authorize(principal, Action.PROCESS_INBOX)
    evidence = await _model_input(session, revision_id)
    current = await _current_editor(session, principal.actor_id)
    return await _queue_proposal(session, evidence, current, language, automatic=False)


async def enqueue_next_development_proposal(session: AsyncSession) -> None:
    sources = [
        source
        for source in await active_development_sources(session, write_lock=True)
        if source.initial_completed_at is not None
    ]
    if not sources:
        return
    active = await session.scalar(
        select(DevelopmentProposal.id)
        .join(Job, Job.id == DevelopmentProposal.job_id)
        .where(
            DevelopmentProposal.automatic.is_(True),
            Job.state.in_((JobState.QUEUED, JobState.RUNNING)),
        )
        .limit(1)
    )
    if active is not None:
        return

    owners: dict[UUID, Principal] = {}
    for source in sources:
        if not {SourceOperation.MODEL, SourceOperation.STORE}.issubset(source.permissions):
            continue
        owner_id = await session.scalar(
            select(SourceHistory.actor_id)
            .where(SourceHistory.source_id == source.id, SourceHistory.action == "enabled")
            .order_by(SourceHistory.version.desc())
            .limit(1)
        )
        if owner_id is not None:
            try:
                owners[source.id] = await _current_editor(session, owner_id)
            except AuthorizationError:
                continue
    if not owners:
        return

    candidates = await session.execute(
        current_development_revisions(sources)
        .with_only_columns(SourceRevision.id, SourceRevision.source_id, SourceRevision.prepared_at)
        .where(
            SourceRevision.source_id.in_(owners),
            SourceRevision.published_at.is_not(None),
            SourceRevision.text.is_not(None),
            SourceHistory.settings["permissions"].contains(
                [SourceOperation.MODEL.value, SourceOperation.STORE.value]
            ),
            ~SourceRevision.id.in_(select(DevelopmentProposal.source_revision_id)),
            ~select(Draft.id).where(Draft.source_revision_id == SourceRevision.id).exists(),
        )
        .limit(20)
    )
    for revision_id, source_id, prepared_at in candidates:
        if prepared_at is None:
            return
        try:
            evidence = await _model_input(session, revision_id)
        except (SourceConflict, SourceNotFound, SourcePermissionDenied):
            continue
        await _queue_proposal(session, evidence, owners[source_id], None, automatic=True)
        return


async def _set_unavailable(session: AsyncSession, lease: Lease) -> None:
    proposal = await session.scalar(
        select(DevelopmentProposal).where(DevelopmentProposal.job_id == lease.job_id)
    )
    if proposal is not None and proposal.decision is None:
        proposal.decision = "unavailable"


async def _existing_draft(
    session: AsyncSession, revision_id: UUID, *, reselect: bool
) -> UUID | None:
    query = select(Draft.id).where(Draft.source_revision_id == revision_id)
    if reselect:
        query = query.where(Draft.archived_at.is_(None))
    rows = await session.scalars(query.order_by(Draft.created_at, Draft.id).limit(1))
    return rows.first()


def build_development_news_handler(provider: DevelopmentNewsProvider) -> PreparedHandler:
    async def prepare(sessions: async_sessionmaker[AsyncSession], lease: Lease) -> Handler:
        async with sessions.begin() as session:
            proposal = await session.scalar(
                select(DevelopmentProposal).where(DevelopmentProposal.job_id == lease.job_id)
            )
            if proposal is None:
                raise InvalidJobPayload("Нет записи подготовки новости разработки")
            reselect = lease.kind == RESELECT_NEWS_KIND
            request_id = proposal.id
            if reselect:
                try:
                    request_id = UUID(str(lease.payload.get("request_id")))
                except ValueError:
                    raise InvalidJobPayload("Нет номера повторного отбора") from None
            expected = {"proposal_id": str(proposal.id)}
            if reselect:
                expected["request_id"] = str(request_id)
            if lease.payload != expected:
                raise InvalidJobPayload("Некорректная задача подготовки новости разработки")
            revision_id = proposal.source_revision_id
            try:
                evidence = await _model_input(session, revision_id)
                await _current_editor(session, proposal.actor_id)
            except (SourceConflict, SourceNotFound, SourcePermissionDenied, AuthorizationError):
                return _set_unavailable
            existing = await _existing_draft(session, revision_id, reselect=reselect)
            if existing is not None:

                async def use_existing(apply_session: AsyncSession, _lease: Lease) -> None:
                    current = await apply_session.get(DevelopmentProposal, proposal.id)
                    if current is not None:
                        current.decision = "already_prepared"
                        current.draft_id = existing

                return use_existing
            selection_request = None
            writing_request = None
            language = Language(proposal.language)
            if proposal.editor_action is None:
                selection_request = DevelopmentSelectionRequest(
                    language,
                    proposal.source_url,
                    proposal.source_date,
                    evidence.text,
                    await _previous_changes(session, revision_id),
                )
            else:
                start, length = proposal.quote_start, proposal.quote_length
                if (
                    proposal.editor_action != "PUBLISH"
                    or proposal.editor_reason is None
                    or start is None
                    or length is None
                    or start + length > len(evidence.text)
                ):
                    raise InvalidJobPayload("Нет решения для подготовки черновика")
                writing_request = DevelopmentNewsRequest(
                    language,
                    proposal.source_url,
                    proposal.source_date,
                    evidence.text,
                    proposal.editor_reason,
                    evidence.text[start : start + length],
                    length=await current_development_length(session, language, proposal.source_url),
                )

        async def verify(session: AsyncSession) -> Principal:
            current = await _model_input(session, revision_id)
            editor = await _current_editor(session, proposal.actor_id)
            if current != evidence or (
                selection_request is not None
                and await _previous_changes(session, revision_id) != selection_request.previous
            ):
                raise RetryJob(utc_now())
            if (
                writing_request is not None
                and writing_request.length
                != await current_development_length(session, language, writing_request.url)
            ):
                raise RetryJob(utc_now())
            return editor

        admitted = False

        async def admit() -> bool:
            nonlocal admitted
            async with sessions.begin() as session:
                try:
                    await verify(session)
                except (SourceConflict, SourceNotFound, SourcePermissionDenied, AuthorizationError):
                    return False
                admitted = await record_model_admission(
                    session, lease, action=_MODEL_ADMISSION_ACTION, expires_at=None
                )
                return admitted

        if lease.expires_at <= utc_now():
            raise LostLease
        selection = None
        result = None
        merge_draft_id = None
        try:
            if selection_request is not None:
                selected = await provider.select_development_news(selection_request, admit)
                if selected is None or not admitted:
                    return _set_unavailable
                selection = DevelopmentSelection.model_validate(selected)
                merge_draft_id = selection.check(selection_request)
            else:
                assert writing_request is not None
                received = await provider.propose_development_news(writing_request, admit)
                if received is None or not admitted:
                    return _set_unavailable
                result = DevelopmentNewsResult.model_validate(received)
                result.check(writing_request)
        except (LostLease, RetryJob):
            raise
        except Exception:
            raise RuntimeError("Ответ модели для новости разработки недоступен") from None

        async def apply(session: AsyncSession, lease: Lease) -> None:
            try:
                editor = await verify(session)
            except (SourceConflict, SourceNotFound, SourcePermissionDenied, AuthorizationError):
                await _set_unavailable(session, lease)
                return
            row = await session.get(DevelopmentProposal, proposal.id)
            if row is None:
                raise InvalidJobPayload("Задача потеряла запись подготовки новости")
            if row.decision is not None:
                return
            row.policy_version = evidence.access.policy_version
            existing_id = await _existing_draft(session, revision_id, reselect=reselect)
            if existing_id is not None:
                row.draft_id = existing_id
                row.decision = "already_prepared"
                return
            if selection is not None:
                row.editor_action = selection.action
                row.editor_reason = selection.reason
                row.merge_draft_id = merge_draft_id
                if selection.action == "PUBLISH":
                    assert selection.evidence_excerpt is not None
                    row.quote_start = evidence.text.index(selection.evidence_excerpt)
                    row.quote_length = len(selection.evidence_excerpt)
                    writer = await enqueue(
                        session,
                        kind=lease.kind,
                        idempotency_key=f"write:{request_id}",
                        payload=lease.payload,
                        now=utc_now(),
                    )
                    row.job_id = writer.id
                elif selection.action == "MERGE":
                    row.decision = "merge"
                elif selection.action == "DIGEST":
                    row.decision = "digest"
                else:
                    row.decision = "skip"
                return
            assert result is not None
            if result.assessment != "significant":
                row.decision = result.assessment
                return
            story = result.story
            assert story is not None and result.evidence_excerpt is not None
            draft = await create_draft(
                session,
                editor,
                language=language,
                text=story.text,
                title=story.title,
                origin=DraftOrigin(
                    kind=MaterialKind.DEVELOPMENT,
                    source_revision_id=revision_id,
                    reader_impact=story.reader_impact,
                ),
                request_id=request_id,
                _working_languages=tuple(map(Language, row.working_languages)),
            )
            row.draft_id = draft.id
            row.decision = "draft_created"
            row.evidence_digest = sha256(result.evidence_excerpt.encode()).hexdigest()

        return apply

    return PreparedHandler(prepare, wait_for_result=True)
