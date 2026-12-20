import re
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import StringConstraints
from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.forward_model_policy import linked_article_source_policy
from aelev_media_engine.editorial.material_probe import _article_identity, resolve_public_article
from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.editorial.selection_models import (
    EditorialCandidateDecision,
    EditorialSelection,
)
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import Lease, enqueue, utc_now
from aelev_media_engine.sources.editorial import (
    _locked_editorial_source,
    eligible_selection_revisions,
)
from aelev_media_engine.sources.models import Source, SourceRevision
from aelev_media_engine.sources.schemas import SourceAccess, SourceKind, SourceOperation
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
)
from aelev_media_engine.worker import (
    Handler,
    InvalidJobPayload,
    PreparedHandler,
)

SELECTION_KIND = "editorial.selection"
_TEXT_LIMIT = 12_000
_REQUIRED_OPERATIONS = (SourceOperation.STORE, SourceOperation.MODEL)

type SelectionTopic = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)
]


@dataclass(frozen=True, slots=True)
class _Input:
    title: str | None = field(repr=False)
    text: str | None = field(repr=False)
    deadline: datetime
    article_link: str | None
    original_loaded: bool


async def enqueue_due_selection(session: AsyncSession, now: datetime, limit: int) -> None:
    """Поставить свежие ревизии в отбор один раз для текущей политики."""
    queued = exists().where(
        Job.kind == SELECTION_KIND,
        Job.idempotency_key == func.concat(SourceRevision.id, ":", Source.policy_version),
    )
    linked = exists().where(Draft.source_revision_id == SourceRevision.id)
    decided = exists().where(EditorialCandidateDecision.revision_id == SourceRevision.id)
    rows = await session.execute(
        eligible_selection_revisions(now).where(~queued, ~linked, ~decided).limit(limit)
    )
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


async def _input(session: AsyncSession, revision_id: UUID, policy: int) -> _Input | None:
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
        or not await session.scalar(
            eligible_selection_revisions(now).where(SourceRevision.id == revision_id)
        )
        or await session.get(EditorialSelection, (revision_id, policy)) is not None
        or await session.scalar(
            select(exists().where(EditorialCandidateDecision.revision_id == revision_id))
        )
        or await session.scalar(select(exists().where(Draft.source_revision_id == revision_id)))
    ):
        return None
    deadline = min(source.expires_at, access.credential_expires_at or source.expires_at)
    if deadline <= now:
        return None
    title, text, adapter, access_mode = (
        await session.execute(
            select(SourceRevision.title, SourceRevision.text, Source.adapter, Source.access)
            .join(Source, Source.id == SourceRevision.source_id)
            .where(SourceRevision.id == revision_id)
        )
    ).one()
    if title is None and text is None:
        return None
    link = None
    if access_mode == SourceAccess.PUBLIC:
        if adapter == "rss":
            link = source.url
        elif adapter == "telegram":
            links = {u.rstrip(".,!;)]") for u in re.findall(r"https://[^\s<>]+", text or "")}
            if len(links) == 1:
                candidate = links.pop()
                try:
                    if urlsplit(candidate).hostname not in {
                        "t.me",
                        "telegram.me",
                        "youtu.be",
                        "www.youtube.com",
                        "youtube.com",
                    }:
                        _article_identity(candidate)
                        link = candidate
                except ValueError:
                    pass
    return _Input(
        title,
        text[:_TEXT_LIMIT] if text else None,
        deadline,
        link,
        original_loaded=source.published_day is not None,
    )


async def _skip_selection(_session: AsyncSession, _lease: Lease) -> None:
    pass


def _identity(url: str | None, text: str) -> str:
    if url is not None:
        value = repr(_article_identity(url))
    else:
        value = " ".join(text.casefold().split())
    return sha256(value.encode()).hexdigest()


async def _duplicate(session: AsyncSession, identity: str, text: str) -> bool:
    # Одновременные опросы разных источников должны создать одного кандидата.
    await session.execute(select(func.pg_advisory_xact_lock(0x41454C4556445550)))
    allowed = eligible_selection_revisions(utc_now()).subquery()
    matches = (
        select(EditorialSelection.progress["identity"].as_string(), SourceRevision.text)
        .join(SourceRevision, SourceRevision.id == EditorialSelection.revision_id)
        .join(
            allowed,
            (allowed.c.id == EditorialSelection.revision_id)
            & (allowed.c.policy_version == EditorialSelection.policy_version),
        )
        .where(EditorialSelection.topic.is_not(None))
    )
    if await session.scalar(
        select(
            matches.where(EditorialSelection.progress["identity"].as_string() == identity).exists()
        )
    ):
        return True
    words = set(re.findall(r"\w+", text.casefold()))
    if len(words) < 16:
        return False
    rows = await session.execute(matches.order_by(EditorialSelection.created_at.desc()).limit(500))
    for _, other in rows:
        if other:
            previous = set(re.findall(r"\w+", other.casefold()))
            if len(previous & words) / len(previous | words) >= 0.93:
                return True
    return False


def build_selection_handler() -> PreparedHandler:
    """Показать оригинал редактору без обращения к поставщику модели."""

    async def prepare(sessions: async_sessionmaker[AsyncSession], lease: Lease) -> Handler:
        revision, policy = _job_payload(lease)
        async with sessions.begin() as session:
            original = await _input(session, revision, policy)
        if original is None:
            return _skip_selection
        article = (
            await resolve_public_article(original.article_link)
            if original.article_link and not original.original_loaded
            else None
        )

        async def apply(session: AsyncSession, _lease: Lease) -> None:
            if await _input(session, revision, policy) != original:
                return
            link = original.article_link
            material: dict[str, object] = {}
            if (
                article is not None
                and await linked_article_source_policy(session, article[0]) is not None
            ):
                link, doc = article
                material = {
                    "article_url": link,
                    "article_title": doc.title[:300],
                    "article_text": doc.text,
                }
            content = original.text or original.title or ""
            identity = _identity(link, content)
            duplicate = await _duplicate(session, identity, content)
            session.add(
                EditorialSelection(
                    revision_id=revision,
                    policy_version=policy,
                    created_at=utc_now(),
                    topic=None if duplicate else "Внешний материал",
                    reason="Повтор публикации."
                    if duplicate
                    else "Оригинал из подключённого источника.",
                    progress={
                        "stage": "duplicate" if duplicate else "pending",
                        "identity": identity,
                        **({} if duplicate else material),
                    },
                )
            )

        return apply

    return PreparedHandler(prepare)
