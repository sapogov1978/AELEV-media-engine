import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Literal, Protocol, Self
from uuid import UUID, uuid4

from pydantic import AfterValidator, BaseModel, ConfigDict, StringConstraints, model_validator
from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base
from aelev_media_engine.editorial.language_settings import read_language_settings
from aelev_media_engine.editorial.language_tags import LANGUAGE_LENGTH
from aelev_media_engine.editorial.model_admission import ModelAdmission, record_model_admission
from aelev_media_engine.editorial.models import Draft, Language, MaterialKind
from aelev_media_engine.editorial.service import DraftOrigin, create_draft
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import Lease, enqueue, utc_now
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
from aelev_media_engine.sources.models import SourceHistory, SourceRevision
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
_MODEL_ADMISSION_ACTION = "development_news.model_admitted"
_MODEL_TIMEOUT = 20.0
_SENTENCE_BREAK = re.compile(r"""[.!?…]+[»”'"]?(?=\s|$)|\n+""")
type Assessment = Literal["significant", "technical_only", "unconfirmed_impact"]
type Decision = Literal[
    "draft_created", "technical_only", "unconfirmed_impact", "unavailable", "already_prepared"
]


class DevelopmentProposal(Base):
    __tablename__ = "editorial_development_proposals"
    __table_args__ = (
        CheckConstraint(
            "decision IN ('draft_created', 'technical_only', 'unconfirmed_impact', "
            "'unavailable', 'already_prepared')",
            name="ck_development_proposals_decision",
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
    policy_version: Mapped[int | None]
    evidence_digest: Mapped[str | None] = mapped_column(String(64))
    draft_id: Mapped[UUID | None] = mapped_column(ForeignKey("editorial_drafts.id"))


@dataclass(frozen=True, slots=True)
class DevelopmentNewsRequest:
    language: Language
    url: str
    source_date: datetime
    text: str = field(repr=False)
    schema_version: Literal[1] = 1
    prompt_version: Literal["v3"] = "v3"


def _valid_text(value: str) -> str:
    if "\x00" in value or not any(character.isalnum() for character in value):
        raise ValueError("Требуется содержательный текст")
    try:
        value.encode()
    except UnicodeError:
        raise ValueError("Текст должен быть в UTF-8") from None
    return value


type NewsTitle = Annotated[
    str, StringConstraints(min_length=1, max_length=300), AfterValidator(_valid_text)
]
type NewsText = Annotated[
    str, StringConstraints(min_length=1, max_length=6000), AfterValidator(_valid_text)
]
type NewsImpact = Annotated[
    str, StringConstraints(min_length=1, max_length=2000), AfterValidator(_valid_text)
]
type ChangelogQuote = Annotated[
    str, StringConstraints(min_length=12, max_length=2000), AfterValidator(_valid_text)
]


class DevelopmentNewsResult(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )

    language: Language
    assessment: Assessment
    title: NewsTitle | None
    text: NewsText | None
    reader_impact: NewsImpact | None
    evidence_excerpt: ChangelogQuote | None

    @model_validator(mode="after")
    def validate_assessment(self) -> Self:
        prose = (self.title, self.text, self.reader_impact)
        elements = (*prose, self.evidence_excerpt)
        if self.assessment == "significant":
            if any(element is None for element in elements):
                raise ValueError("Для новости требуются текст, практический эффект и цитата")
            for part in prose:
                assert part is not None
                if ";" in part:
                    raise ValueError("В тексте новости недопустима точка с запятой")
                if self.language.base == "ru" and any(
                    len(sentence.split()) > 20 for sentence in _SENTENCE_BREAK.split(part)
                ):
                    raise ValueError("Предложение в новости должно содержать не более 20 слов")
        elif any(element is not None for element in elements):
            raise ValueError("Пропущенное изменение не формирует новость")
        return self


class DevelopmentNewsProvider(Protocol):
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
        raise SourceConflict("Для новости нужна датированная ревизия публичного ченджлога AELEV")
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


async def _existing_draft(session: AsyncSession, revision_id: UUID) -> UUID | None:
    rows = await session.scalars(
        select(Draft.id)
        .where(Draft.source_revision_id == revision_id)
        .order_by(Draft.created_at, Draft.id)
        .limit(1)
    )
    return rows.first()


def build_development_news_handler(provider: DevelopmentNewsProvider) -> PreparedHandler:
    async def prepare(sessions: async_sessionmaker[AsyncSession], lease: Lease) -> Handler:
        async with sessions.begin() as session:
            proposal = await session.scalar(
                select(DevelopmentProposal).where(DevelopmentProposal.job_id == lease.job_id)
            )
            if proposal is None or lease.payload != {"proposal_id": str(proposal.id)}:
                raise InvalidJobPayload("Некорректная задача подготовки новости разработки")
            revision_id = proposal.source_revision_id
            try:
                evidence = await _model_input(session, revision_id)
                await _current_editor(session, proposal.actor_id)
            except (SourceConflict, SourceNotFound, SourcePermissionDenied, AuthorizationError):
                return _set_unavailable
            existing = await _existing_draft(session, revision_id)
            if existing is not None:

                async def use_existing(apply_session: AsyncSession, _lease: Lease) -> None:
                    current = await apply_session.get(DevelopmentProposal, proposal.id)
                    if current is not None:
                        current.decision = "already_prepared"
                        current.draft_id = existing

                return use_existing
            request = DevelopmentNewsRequest(
                Language(proposal.language),
                proposal.source_url,
                proposal.source_date,
                evidence.text,
            )

        admitted = False

        async def admit() -> bool:
            nonlocal admitted
            async with sessions.begin() as session:
                try:
                    current = await _model_input(session, revision_id)
                    await _current_editor(session, proposal.actor_id)
                except (SourceConflict, SourceNotFound, SourcePermissionDenied, AuthorizationError):
                    return False
                if current != evidence:
                    raise RetryJob(utc_now())
                admitted = await record_model_admission(
                    session, lease, action=_MODEL_ADMISSION_ACTION, expires_at=None
                )
                return admitted

        remaining = (lease.expires_at - utc_now()).total_seconds()
        if remaining <= 0:
            raise LostLease
        try:
            async with asyncio.timeout(min(remaining, _MODEL_TIMEOUT)):
                received = await provider.propose_development_news(request, admit)
        except (LostLease, RetryJob):
            raise
        except Exception:
            raise RuntimeError("Ответ модели для новости разработки недоступен") from None

        if received is None or not admitted:
            return _set_unavailable
        result = DevelopmentNewsResult.model_validate(received)
        if result.language != request.language or (
            result.evidence_excerpt is not None and result.evidence_excerpt not in evidence.text
        ):
            raise ValueError("Ответ модели не соответствует точной ревизии ченджлога")

        async def apply(session: AsyncSession, lease: Lease) -> None:
            try:
                current = await _model_input(session, revision_id)
                editor = await _current_editor(session, proposal.actor_id)
            except (SourceConflict, SourceNotFound, SourcePermissionDenied, AuthorizationError):
                await _set_unavailable(session, lease)
                return
            if current != evidence:
                raise RetryJob(utc_now())
            row = await session.get(DevelopmentProposal, proposal.id)
            if row is None:
                raise InvalidJobPayload("Задача потеряла запись подготовки новости")
            if row.decision is not None:
                return
            row.policy_version = current.access.policy_version
            if result.assessment != "significant":
                row.decision = result.assessment
                return
            existing_id = await _existing_draft(session, revision_id)
            if existing_id is not None:
                row.draft_id = existing_id
                row.decision = "already_prepared"
                return
            if (
                result.text is None
                or result.reader_impact is None
                or result.evidence_excerpt is None
            ):
                raise ValueError("У новости отсутствует подтверждённый эффект")
            draft = await create_draft(
                session,
                editor,
                language=request.language,
                text=result.text,
                title=result.title,
                origin=DraftOrigin(
                    kind=MaterialKind.DEVELOPMENT,
                    source_revision_id=revision_id,
                    reader_impact=result.reader_impact,
                ),
                request_id=row.id,
                _working_languages=tuple(map(Language, row.working_languages)),
            )
            row.draft_id = draft.id
            row.decision = "draft_created"
            row.evidence_digest = sha256(result.evidence_excerpt.encode()).hexdigest()

        return apply

    return PreparedHandler(prepare)
