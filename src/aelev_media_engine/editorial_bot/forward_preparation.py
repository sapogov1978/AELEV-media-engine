import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Annotated, Literal, Protocol, Self
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.forward_model_policy import (
    ForwardSourcePolicy,
    forwarded_source_policy,
    linked_article_source_policy,
)
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.editorial.language_settings import read_language_settings
from aelev_media_engine.editorial.material_probe import (
    LinkedArticleUnavailable,
    TelegramMaterialUnavailable,
    detect_material_language,
    read_forwarded_telegram_material,
    read_linked_article,
)
from aelev_media_engine.editorial.model_admission import ModelAdmission, record_model_admission
from aelev_media_engine.editorial.models import Language, MaterialKind
from aelev_media_engine.editorial.service import ExternalMaterial, external_expires_at
from aelev_media_engine.editorial.story_quality import RelatedStory
from aelev_media_engine.editorial_bot.intake import (
    ForwardedDraftExists,
    find_forwarded_draft,
    lock_forwarded_post,
    make_forwarded_draft,
)
from aelev_media_engine.editorial_bot.models import EditorialBotInput, ForwardedPost
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import Lease, enqueue, lock_current_lease, utc_now
from aelev_media_engine.security.access import (
    Action,
    AuthorizationError,
    Principal,
    authorize,
    principal_for_actor,
    record_audit,
)
from aelev_media_engine.security.models import Actor, SecurityAudit
from aelev_media_engine.worker import (
    DeferJob,
    Handler,
    InvalidJobPayload,
    LostLease,
    PreparedHandler,
    RetryJob,
)

FORWARD_PREPARATION_KIND = "editorial.forward_preparation"
_MODEL_ADMISSION = "forward_preparation.model_admitted"
_MATERIAL_SELECTED = "forward_preparation.material_selected"
_MODEL_TIMEOUT = 20.0

type _Outcome = Literal["ready", "blocked", "unavailable", "article_unavailable", "needs_editor"]
type ForwardPreparationState = Literal["queued", "preparing", "failed"] | _Outcome
_OUTCOME_VALUES: tuple[_Outcome, ...] = (
    "ready",
    "blocked",
    "unavailable",
    "article_unavailable",
    "needs_editor",
)
_OUTCOMES: dict[str, _Outcome] = {
    f"forward_preparation.{outcome}": outcome for outcome in _OUTCOME_VALUES
}


@dataclass(frozen=True, slots=True)
class ForwardCommentRequest:
    language: Language
    source_url: str
    text: str = field(repr=False)
    title: str | None = field(default=None, repr=False)
    article_url: str | None = None
    telegram_text: str | None = field(default=None, repr=False)
    editorial_reason: str | None = field(default=None, repr=False)
    feedback: str | None = field(default=None, repr=False)
    strategy: str | None = None
    previous_comment: str | None = field(default=None, repr=False)
    related: tuple[RelatedStory, ...] = field(default=(), repr=False)


class InvalidComment(ValueError):
    """Автору требуется исправить текст по конкретному замечанию."""


class ForwardCommentResult(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )

    title: Annotated[str, StringConstraints(min_length=1, max_length=300)] | None
    text: Annotated[str, StringConstraints(min_length=1, max_length=6000)] | None
    evidence_excerpt: Annotated[str, StringConstraints(min_length=12, max_length=2000)] | None

    @model_validator(mode="after")
    def complete_comment(self) -> Self:
        fields = (self.title, self.text, self.evidence_excerpt)
        if all(value is None for value in fields):
            return self
        for value in fields:
            if value is None or "\x00" in value or not any(char.isalnum() for char in value):
                raise ValueError("Для комментария нужны заголовок, текст и подтверждение")
            value.encode()
        return self


class ForwardCommentProvider(Protocol):
    async def propose_forward_comment(
        self, request: ForwardCommentRequest, admit: ModelAdmission
    ) -> ForwardCommentResult | None: ...


@dataclass(frozen=True, slots=True)
class _Input:
    principal: Principal
    source_url: str
    published_at: datetime
    deadline: datetime
    policy: ForwardSourcePolicy


async def enqueue_forward_preparation(
    session: AsyncSession, post: ForwardedPost, *, now: datetime
) -> None:
    deadline = external_expires_at(MaterialKind.EXTERNAL, post.published_at)
    if post.url is None or deadline is None or not post.published_at <= now < deadline:
        return
    await enqueue(
        session,
        kind=FORWARD_PREPARATION_KIND,
        idempotency_key=str(post.id),
        payload={"post_id": str(post.id)},
        now=now,
    )


async def read_forward_preparation(
    session: AsyncSession, post: ForwardedPost
) -> ForwardPreparationState | None:
    return (await read_forward_preparations(session, [post])).get(post.id)


def _preparation_state(state: JobState, code: str | None) -> ForwardPreparationState:
    if state is JobState.QUEUED:
        return "queued"
    if state is JobState.RUNNING:
        return "preparing"
    if state is JobState.DEAD_LETTER:
        return "failed"
    return _OUTCOMES.get(code, "needs_editor") if code is not None else "needs_editor"


async def read_forward_preparations(
    session: AsyncSession, posts: list[ForwardedPost]
) -> dict[UUID, ForwardPreparationState]:
    post_ids = {str(post.id): post.id for post in posts}
    if not post_ids:
        return {}
    jobs = await session.execute(
        select(Job.idempotency_key, Job.state, SecurityAudit.action)
        .outerjoin(
            SecurityAudit,
            (SecurityAudit.subject_id == Job.id) & SecurityAudit.action.in_(tuple(_OUTCOMES)),
        )
        .where(Job.kind == FORWARD_PREPARATION_KIND, Job.idempotency_key.in_(post_ids))
    )
    return {post_ids[key]: _preparation_state(state, outcome) for key, state, outcome in jobs}


def _post_id(lease: Lease) -> UUID:
    value = lease.payload.get("post_id")
    if set(lease.payload) == {"post_id"} and isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            pass
    raise InvalidJobPayload("Задача подготовки требует сохранённую пересылку")


async def _input(
    session: AsyncSession, post_id: UUID, *, lock_post: bool = False
) -> _Input | _Outcome:
    if lock_post:
        await lock_forwarded_post(session, post_id)
    post = await session.get(ForwardedPost, post_id, populate_existing=True)
    if post is None or post.url is None:
        return "unavailable"
    actor = await session.scalar(
        select(Actor).where(Actor.id == post.owner_id, Actor.enabled).with_for_update(read=True)
    )
    if actor is None:
        return "blocked"
    principal = await principal_for_actor(session, actor)
    try:
        authorize(principal, Action.PROCESS_INBOX)
    except AuthorizationError:
        return "blocked"
    existing = await find_forwarded_draft(session, principal, post)
    if existing is not None:
        return "ready" if existing.deleted_at is None else "unavailable"
    now = utc_now()
    deadline = external_expires_at(MaterialKind.EXTERNAL, post.published_at)
    if deadline is None or not post.published_at <= now < deadline:
        return "unavailable"
    editing = await session.scalar(
        select(EditorialBotInput.id)
        .where(
            EditorialBotInput.action.in_(("compose_title", "compose_body")),
            EditorialBotInput.data["kind"].as_string() == "forward",
            EditorialBotInput.data["subject"].as_string() == str(post_id),
            EditorialBotInput.expires_at > now,
        )
        .limit(1)
    )
    if editing is not None:
        raise DeferJob(min(now + timedelta(minutes=1), deadline))
    policy = await forwarded_source_policy(session, post, post.url)
    if policy is None:
        return "blocked"
    return _Input(principal, post.url, post.published_at, deadline, policy)


def _finish(outcome: _Outcome) -> Handler:
    async def apply(session: AsyncSession, lease: Lease) -> None:
        record_audit(
            session,
            actor_id=None,
            subject_id=lease.job_id,
            action=f"forward_preparation.{outcome}",
            now=utc_now(),
        )

    return apply


async def _retry_material(
    sessions: async_sessionmaker[AsyncSession], lease: Lease, deadline: datetime, outcome: _Outcome
) -> Handler:
    retry_at = utc_now() + timedelta(minutes=1)
    async with sessions.begin() as session:
        job = await session.get(Job, lease.job_id)
        if job is not None and job.attempts < job.max_attempts and retry_at < deadline:
            raise RetryJob(retry_at) from None
    return _finish(outcome)


async def _pin_material(session: AsyncSession, lease: Lease, article_url: str | None) -> bool:
    if not await lock_current_lease(session, lease, now=utc_now()):
        raise LostLease
    selection = uuid5(lease.job_id, article_url or "")
    existing = await session.scalar(
        select(SecurityAudit.id).where(
            SecurityAudit.subject_id == lease.job_id, SecurityAudit.action == _MATERIAL_SELECTED
        )
    )
    if existing is not None:
        return selection == existing
    session.add(
        SecurityAudit(
            id=selection,
            actor_id=None,
            subject_id=lease.job_id,
            action=_MATERIAL_SELECTED,
            occurred_at=utc_now(),
        )
    )
    return True


def build_forward_preparation_handler(
    provider: ForwardCommentProvider, *, image_storage: ImageStorage | None = None
) -> PreparedHandler:
    async def prepare(sessions: async_sessionmaker[AsyncSession], lease: Lease) -> Handler:
        post_id = _post_id(lease)
        async with sessions.begin() as session:
            original = await _input(session, post_id)
        if isinstance(original, str):
            return _finish(original)

        try:
            source = await read_forwarded_telegram_material(
                original.source_url, original.published_at
            )
        except TelegramMaterialUnavailable:
            return await _retry_material(sessions, lease, original.deadline, "unavailable")
        if source is None:
            return _finish("unavailable")
        if source.ambiguous_article:
            return _finish("needs_editor")
        original_language = detect_material_language(source.text)
        article_url = source.primary_article_url

        async def current_article_policy(session: AsyncSession) -> ForwardSourcePolicy | None:
            return await linked_article_source_policy(session, article_url) if article_url else ()

        async with sessions.begin() as session:
            article_policy = await current_article_policy(session)
            if article_policy is None:
                return _finish("blocked")
            if not await _pin_material(session, lease, article_url):
                return _finish("needs_editor")
        try:
            article = await read_linked_article(article_url) if article_url else None
        except LinkedArticleUnavailable:
            return await _retry_material(sessions, lease, original.deadline, "article_unavailable")
        material_language = article.language if article is not None else original_language
        known_language = material_language or original_language
        async with sessions() as session:
            profile = await read_language_settings(session)
        chosen = next(
            (
                lang
                for lang in profile.languages
                if known_language and lang.base == known_language.base
            ),
            profile.primary_language,
        )
        request = ForwardCommentRequest(
            language=chosen,
            source_url=original.source_url,
            text=article.text if article is not None else source.text,
            title=article.title if article is not None else None,
            article_url=article_url,
            telegram_text=source.text[:2000] if article is not None else None,
        )
        admitted = False

        async def admit() -> bool:
            nonlocal admitted
            async with sessions.begin() as session:
                if (
                    await _input(session, post_id) != original
                    or await current_article_policy(session) != article_policy
                ):
                    return False
                admitted = await record_model_admission(
                    session, lease, action=_MODEL_ADMISSION, expires_at=original.deadline
                )
                return admitted

        remaining = (lease.expires_at - utc_now()).total_seconds()
        if remaining <= 0:
            raise LostLease
        try:
            async with asyncio.timeout(min(remaining, _MODEL_TIMEOUT)):
                raw = await provider.propose_forward_comment(request, admit)
            result = ForwardCommentResult.model_validate(raw) if raw is not None else None
        except (RetryJob, LostLease):
            raise
        except (ValidationError, UnicodeError):
            return _finish("needs_editor")
        except Exception:
            raise RuntimeError("Подготовка комментария временно недоступна") from None
        if not admitted:
            async with sessions.begin() as session:
                current = await _input(session, post_id)
            return _finish(current if isinstance(current, str) else "blocked")
        if (
            result is None
            or result.text is None
            or result.evidence_excerpt is None
            or result.evidence_excerpt not in request.text
        ):
            return _finish("needs_editor")

        async def apply(session: AsyncSession, lease: Lease) -> None:
            current = await _input(session, post_id, lock_post=True)
            if isinstance(current, str):
                await _finish(current)(session, lease)
                return
            if current != original or await current_article_policy(session) != article_policy:
                await _finish("blocked")(session, lease)
                return
            if not await lock_current_lease(session, lease, now=utc_now()):
                raise LostLease
            assert result.text is not None
            try:
                await make_forwarded_draft(
                    session,
                    current.principal,
                    post_id,
                    language=request.language,
                    title=result.title,
                    text=result.text,
                    material=ExternalMaterial(article_url=article_url, language=material_language),
                    image_storage=image_storage,
                    require_new=True,
                    _material_verified=True,
                    _working_languages=profile.languages,
                )
            except ForwardedDraftExists:
                pass
            await _finish("ready")(session, lease)

        return apply

    return PreparedHandler(prepare)
