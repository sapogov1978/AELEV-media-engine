import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Literal, Protocol, Self
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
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
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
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
from aelev_media_engine.editorial.story_context import background, related_stories
from aelev_media_engine.editorial.story_quality import (
    MAX_VERSIONS,
    ContextCitation,
    ContextFragment,
    RelatedStory,
    StoryBrief,
    StoryEvidence,
    StoryReview,
)
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import Lease, enqueue, utc_now
from aelev_media_engine.publication.development_length import (
    CaptionLengthError,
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
    lock_development_selection,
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
FILTERED_DECISIONS = (
    "duplicate",
    "quality_rejected",
    "technical_only",
    "unconfirmed_impact",
    "merge",
    "digest",
    "skip",
)
CONTEXT_SIZE = 8
CONTEXT_LENGTH = 480
type Assessment = Literal["significant", "unconfirmed_impact"]
type Decision = Literal[
    "duplicate",
    "quality_rejected",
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
            "decision IN ('duplicate', 'quality_rejected', 'draft_created', "
            "'technical_only', 'unconfirmed_impact', "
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
    progress: Mapped[dict[str, JsonValue] | None] = mapped_column(JSONB(none_as_null=True))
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
    url: str = ""


@dataclass(frozen=True, slots=True)
class DevelopmentSelectionRequest:
    language: Language
    url: str
    source_date: datetime
    text: str = field(repr=False)
    previous: tuple[PriorChange, ...] = field(repr=False)
    prompt_version: Literal["editor-v5"] = "editor-v5"


@dataclass(frozen=True, slots=True)
class DevelopmentNewsRequest:
    language: Language
    url: str
    source_date: datetime
    text: str = field(repr=False)
    reason: str = field(repr=False)
    excerpt: str = field(repr=False)
    length: DevelopmentLength | None = None
    brief: StoryBrief | None = None
    context: tuple[ContextFragment, ...] = field(default=(), repr=False)
    feedback: str | None = field(default=None, repr=False)
    previous_text: str | None = field(default=None, repr=False)
    schema_version: Literal[6] = 6
    prompt_version: Literal["writer-v9"] = "writer-v9"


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
    brief: StoryBrief | None
    reason: Annotated[
        str, StringConstraints(min_length=1, max_length=600), AfterValidator(_valid_text)
    ]
    evidence_excerpt: ChangelogQuote | None
    merge_with: Annotated[int, Field(ge=1, le=CONTEXT_SIZE)] | None

    def check(self, request: DevelopmentSelectionRequest) -> UUID | None:
        if (self.action == "PUBLISH") != (self.brief is not None):
            raise ValueError("Только для отдельного поста нужно полное задание редактора")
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
    context_citations: list[ContextCitation] = Field(max_length=6)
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
        for citation in story.context_citations:
            citation.check(request.context)
        if request.length is not None:
            request.length.check(self.language, request.url, story.title, story.full_text)


@dataclass(frozen=True, slots=True)
class StoryReviewRequest:
    writing: DevelopmentNewsRequest = field(repr=False)
    story: DevelopmentStory = field(repr=False)
    related: tuple[RelatedStory, ...] = field(repr=False)


type DocumentLoader = Callable[[str, str], Awaitable[tuple[ContextFragment, ...]]]


class StoryProgress(_DevelopmentResponse):
    brief: StoryBrief
    context: list[ContextFragment] = Field(default_factory=list)
    candidate: DevelopmentNewsResult | None = None
    reviews: list[StoryReview] = Field(default_factory=list, max_length=MAX_VERSIONS)
    history: str | None = None
    versions: int = Field(default=0, ge=0, le=MAX_VERSIONS)
    revision_note: str | None = None
    evidence: list[StoryEvidence] = Field(default_factory=list)

    def finish(self) -> dict[str, JsonValue]:
        # После решения в журнале остаются ссылки, задание и замечания.
        return self.model_dump(mode="json", exclude={"context", "candidate", "history"})


class DevelopmentNewsProvider(Protocol):
    async def review_development_news(
        self, request: StoryReviewRequest, admit: ModelAdmission
    ) -> StoryReview | None: ...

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
            SourceRevision.url,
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
        PriorChange(date.date().isoformat(), body, target, link)
        for date, body, target, link in changes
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
        proposal.progress = None


async def _existing_draft(
    session: AsyncSession, revision_id: UUID, *, reselect: bool
) -> UUID | None:
    query = select(Draft.id).where(Draft.source_revision_id == revision_id)
    if reselect:
        query = query.where(Draft.archived_at.is_(None))
    rows = await session.scalars(query.order_by(Draft.created_at, Draft.id).limit(1))
    return rows.first()


async def _related(
    session: AsyncSession, revision_id: UUID, topic: str
) -> tuple[RelatedStory, ...]:
    # Не передаём текст, который мог изменить редактор, и адреса чужих постов.
    r, p = SourceRevision, DevelopmentProposal
    permissions = [SourceOperation.MODEL.value, SourceOperation.STORE.value]
    rows = await session.execute(
        select(
            Source.url,
            p.editor_reason,
            p.progress["brief"]["assumption"].as_string(),
            p.progress["brief"]["lesson"].as_string(),
            func.substr(r.text, p.quote_start + 1, func.least(p.quote_length, 280)),
        )
        .join_from(p, r, r.id == p.source_revision_id)
        .join(Source, Source.id == r.source_id)
        .join(
            SourceHistory,
            (SourceHistory.source_id == Source.id) & (SourceHistory.version == r.source_version),
        )
        .join(Draft, Draft.id == p.draft_id)
        .where(
            r.id != revision_id,
            p.decision == "draft_created",
            p.editor_reason.is_not(None),
            Source.kind == "development",
            Source.status == "active",
            Source.access == "public",
            Source.permissions.contains(permissions),
            SourceHistory.settings["permissions"].contains(permissions),
            SourceHistory.settings["url"].as_string() == Source.url,
            SourceHistory.settings["access"].as_string() == "public",
            Source.policy_version == p.policy_version,
            r.deleted.is_(False),
            r.text.is_not(None),
            Draft.archived_at.is_(None),
            Draft.deleted_at.is_(None),
        )
        .order_by(p.source_date.desc(), p.id)
    )
    return related_stories(
        [
            RelatedStory(
                title="/".join(urlsplit(url).path.split("/")[1:3]),
                summary=" ".join(filter(None, (reason, quote, assumption, lesson))),
            )
            for url, reason, assumption, lesson, quote in rows
        ],
        topic,
    )


async def _advance(session: AsyncSession, row: DevelopmentProposal, lease: Lease, key: str) -> None:
    job = await enqueue(
        session, kind=lease.kind, idempotency_key=key, payload=lease.payload, now=utc_now()
    )
    row.job_id = job.id


def build_development_news_handler(
    provider: DevelopmentNewsProvider, *, documents: DocumentLoader | None = None
) -> PreparedHandler:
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
            progress = (
                StoryProgress.model_validate(proposal.progress) if proposal.progress else None
            )
            review_request = None
            changed_limit: str | None = None
            selection_request = None
            writing_request = None
            language = Language(proposal.language)
            previous = await _previous_changes(session, revision_id)
            history = tuple(ContextFragment(url=p.url, text=p.excerpt) for p in previous)
            history_digest = sha256(
                repr([(p.url, p.excerpt) for p in previous]).encode()
            ).hexdigest()
            # У старого задания автора ещё нет задания редактора. Повторяем только отбор.
            if progress is None:
                selection_request = DevelopmentSelectionRequest(
                    language,
                    proposal.source_url,
                    proposal.source_date,
                    evidence.text,
                    previous,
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
                if proposal.policy_version != evidence.access.policy_version or (
                    progress.history and progress.history != history_digest
                ):
                    return _set_unavailable
                topic = proposal.editor_reason + " " + evidence.text[start : start + length]
                writing_request = DevelopmentNewsRequest(
                    language,
                    proposal.source_url,
                    proposal.source_date,
                    evidence.text,
                    proposal.editor_reason,
                    evidence.text[start : start + length],
                    length=await current_development_length(session, language, proposal.source_url),
                    brief=progress.brief,
                    context=tuple(progress.context),
                    feedback=progress.revision_note,
                )
                if progress.candidate:
                    candidate = progress.candidate.story
                    if not candidate:
                        raise InvalidJobPayload("Нет текста новости для проверки")
                    if progress.revision_note is None:
                        try:
                            progress.candidate.check(writing_request)
                        except CaptionLengthError as error:
                            # После ответа автора могли изменить набор включённых площадок.
                            changed_limit = str(error)
                        else:
                            related = await _related(
                                session,
                                revision_id,
                                writing_request.excerpt + " " + candidate.full_text,
                            )
                            review_request = StoryReviewRequest(writing_request, candidate, related)
                    else:
                        writing_request = replace(
                            writing_request,
                            previous_text=candidate.title + "\n\n" + candidate.full_text,
                        )
        if writing_request is not None and progress is not None and progress.history is None:
            docs = await documents(writing_request.url, topic) if documents else ()
            writing_request = replace(writing_request, context=background(docs, history, topic))

        async def verify(session: AsyncSession) -> Principal:
            if review_request:
                await lock_development_selection(session)
            current = await _model_input(session, revision_id)
            editor = await _current_editor(session, proposal.actor_id)
            if current != evidence or await _previous_changes(session, revision_id) != previous:
                raise RetryJob(utc_now())
            if (
                review_request
                and await _related(
                    session,
                    revision_id,
                    review_request.writing.excerpt + " " + review_request.story.full_text,
                )
                != review_request.related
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
        length_note: str | None = None
        review = None
        merge_draft_id = None
        try:
            if selection_request is not None:
                selected = await provider.select_development_news(selection_request, admit)
                if selected is None or not admitted:
                    return _set_unavailable
                selection = DevelopmentSelection.model_validate(selected)
                merge_draft_id = selection.check(selection_request)
            elif review_request is not None:
                assessed = await provider.review_development_news(review_request, admit)
                if assessed is None or not admitted:
                    return _set_unavailable
                review = StoryReview.model_validate(assessed)
                review.check(review_request.related)
            elif changed_limit is not None:
                assert progress is not None
                result = progress.candidate
                length_note = changed_limit
            else:
                assert writing_request is not None
                received = await provider.propose_development_news(writing_request, admit)
                if received is None or not admitted:
                    return _set_unavailable
                result = DevelopmentNewsResult.model_validate(received)
                try:
                    result.check(writing_request)
                except CaptionLengthError as error:
                    length_note = str(error)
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
                row.quote_start = row.quote_length = None
                row.editor_action = selection.action
                row.editor_reason = selection.reason
                row.merge_draft_id = merge_draft_id
                if selection.action == "PUBLISH":
                    assert selection.evidence_excerpt is not None
                    row.quote_start = evidence.text.index(selection.evidence_excerpt)
                    row.quote_length = len(selection.evidence_excerpt)
                    assert selection.brief is not None
                    row.progress = StoryProgress(brief=selection.brief).model_dump(mode="json")
                    await _advance(session, row, lease, f"author:1:{request_id}")
                elif selection.action == "MERGE":
                    row.decision = "merge"
                elif selection.action == "DIGEST":
                    row.decision = "digest"
                else:
                    row.decision = "skip"
                return
            assert progress is not None and writing_request is not None
            if review is None:
                assert result is not None
                if result.assessment != "significant":
                    row.decision = result.assessment
                    row.progress = progress.finish()
                    return
                state = progress.model_copy(
                    update={
                        "candidate": result,
                        "context": list(writing_request.context),
                        "history": history_digest,
                        "versions": progress.versions + (1 if changed_limit is None else 0),
                        "revision_note": length_note,
                    }
                )
                if length_note and state.versions >= MAX_VERSIONS:
                    row.decision = "quality_rejected"
                    row.progress = state.finish()
                    return
                row.progress = state.model_dump(mode="json")
                next_step = (
                    f"author:{state.versions + 1}" if length_note else f"review:{state.versions}"
                )
                await _advance(session, row, lease, f"{next_step}:{request_id}")
                return

            assert review_request is not None
            story = review_request.story
            reviews = [*progress.reviews, review]
            state = progress.model_copy(
                update={
                    "reviews": reviews,
                    "evidence": [
                        StoryEvidence(url=row.source_url, claim=claim, quote=quote)
                        for claim, quote in (
                            (story.cause, story.cause_excerpt),
                            (story.solution, story.solution_excerpt),
                            (story.project_gain, story.gain_excerpt),
                        )
                    ]
                    + [
                        StoryEvidence(
                            url=writing_request.context[c.fragment - 1].url,
                            claim=c.claim,
                            quote=c.quote,
                        )
                        for c in story.context_citations
                    ],
                }
            )
            if not review.accepted:
                if review.duplicate_of is not None or state.versions >= MAX_VERSIONS:
                    row.decision = (
                        "duplicate" if review.duplicate_of is not None else "quality_rejected"
                    )
                    row.progress = state.finish()
                else:
                    row.progress = state.model_copy(
                        update={"revision_note": review.feedback}
                    ).model_dump(mode="json")
                    await _advance(session, row, lease, f"author:{state.versions + 1}:{request_id}")
                return
            row.progress = state.finish()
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
            row.evidence_digest = sha256(writing_request.excerpt.encode()).hexdigest()

        return apply

    return PreparedHandler(prepare, wait_for_result=True)
