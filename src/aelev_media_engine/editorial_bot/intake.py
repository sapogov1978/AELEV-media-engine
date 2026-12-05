import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import json_request_body, read_json_request
from aelev_media_engine.editorial.api import DraftView, MaterialInput, TextInput, _draft_view
from aelev_media_engine.editorial.forward_model_policy import forwarded_source_policy
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.editorial.models import Draft, Language, MaterialKind
from aelev_media_engine.editorial.service import (
    DraftConflict,
    DraftNotFound,
    DraftOrigin,
    ExternalMaterial,
    check_external_freshness,
    create_draft,
    external_expires_at,
)
from aelev_media_engine.editorial_bot.models import ForwardedPost
from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.publication.models import ExternalRelease, PublicationSchedule
from aelev_media_engine.security.access import Action, AuthorizationError, Principal, authorize
from aelev_media_engine.security.api import BearerCredentials, require_api_session
from aelev_media_engine.source_adapters.contracts import text_value
from aelev_media_engine.sources.schemas import SourceOperation
from aelev_media_engine.worker import Clock

_PUBLIC_USERNAME = re.compile(r"[A-Za-z0-9_]{1,32}")
_FORWARD_LOCK_NAMESPACE = 0x46574444


class ForwardedPostView(BaseModel):
    id: UUID
    url: str | None
    source_name: str | None
    published_at: datetime
    received_at: datetime
    status: Literal[
        "awaiting_comment",
        "missing_link",
        "expired",
        "queued",
        "preparing",
        "ready",
        "blocked",
        "unavailable",
        "article_unavailable",
        "needs_editor",
        "failed",
    ]


class ForwardedDraftInput(TextInput, MaterialInput):
    pass


class ForwardedDraftExists(DraftConflict):
    def __init__(self, draft_id: UUID) -> None:
        self.draft_id = draft_id
        super().__init__("Комментарий уже сохранён. Откройте существующий черновик.")


async def lock_forwarded_post(session: AsyncSession, post_id: UUID) -> None:
    key = int.from_bytes(sha256(post_id.bytes).digest()[:4], "big", signed=True)
    await session.execute(select(func.pg_advisory_xact_lock(_FORWARD_LOCK_NAMESPACE, key)))


@dataclass(frozen=True, slots=True)
class _Origin:
    published_at: datetime
    source_name: str | None = None
    url: str | None = None
    chat_id: int | None = None
    message_id: int | None = None


def _positive_id(value: object) -> int | None:
    return value if type(value) is int and 0 < value <= 2**63 - 1 else None


def _channel_origin(origin: dict[str, object], published_at: datetime) -> _Origin | None:
    chat = origin.get("chat")
    if not isinstance(chat, dict) or chat.get("type") != "channel":
        return None
    chat_id = chat.get("id")
    message_id = _positive_id(origin.get("message_id"))
    if type(chat_id) is not int or not -(2**52) < chat_id < 0 or message_id is None:
        return None
    name = text_value(chat.get("title"), max_length=300)
    username = chat.get("username")
    if isinstance(username, str) and _PUBLIC_USERNAME.fullmatch(username):
        return _Origin(
            published_at,
            name or f"@{username}",
            f"https://t.me/{username.lower()}/{message_id}",
            chat_id,
            message_id,
        )
    return _Origin(published_at, name, chat_id=chat_id, message_id=message_id)


def _forward_origin(value: object) -> _Origin | None:
    if not isinstance(value, dict) or (timestamp := _positive_id(value.get("date"))) is None:
        return None
    try:
        published_at = datetime.fromtimestamp(timestamp, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    match value.get("type"):
        case "channel":
            return _channel_origin(value, published_at)
        case "chat":
            chat = value.get("sender_chat")
            name = text_value(chat.get("title"), max_length=300) if isinstance(chat, dict) else None
            return _Origin(published_at, name)
        case "hidden_user" | "user":
            return _Origin(published_at)
        case _:
            return None


async def accept_forwarded_post(
    session: AsyncSession,
    principal: Principal,
    update_id: int,
    origin_data: object,
    *,
    now: datetime,
) -> ForwardedPost | None:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    origin = _forward_origin(origin_data)
    if origin is None:
        return None
    post = await session.scalar(
        insert(ForwardedPost)
        .values(
            id=uuid4(),
            owner_id=principal.actor_id,
            received_at=as_utc(now),
            published_at=origin.published_at,
            source_name=origin.source_name,
            url=origin.url,
            delivery_id=update_id,
            origin_chat_id=origin.chat_id,
            origin_message_id=origin.message_id,
        )
        .on_conflict_do_nothing()
        .returning(ForwardedPost)
    )
    if post is not None:
        return post
    by_delivery = ForwardedPost.delivery_id == update_id
    condition = by_delivery
    if origin.chat_id is not None:
        by_origin = (ForwardedPost.origin_chat_id == origin.chat_id) & (
            ForwardedPost.origin_message_id == origin.message_id
        )
        condition = or_(by_delivery, by_origin)
    return (await session.scalars(select(ForwardedPost).where(condition))).one_or_none()


async def list_forwarded_posts(
    session: AsyncSession, principal: Principal, *, limit: int = 20, offset: int = 0
) -> list[ForwardedPost]:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    posts = await session.scalars(
        select(ForwardedPost)
        .order_by(ForwardedPost.received_at.desc(), ForwardedPost.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(posts)


async def find_forwarded_draft(
    session: AsyncSession, principal: Principal, post: ForwardedPost
) -> Draft | None:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    if post.url is None:
        return None
    started = select(ExternalRelease.draft_id).where(ExternalRelease.draft_id == Draft.id).exists()
    queued = (
        select(PublicationSchedule.draft_id)
        .where(PublicationSchedule.draft_id == Draft.id)
        .exists()
    )
    candidates = await session.scalars(
        select(Draft)
        .where(
            Draft.kind == MaterialKind.EXTERNAL,
            Draft.request_id == post.id,
            Draft.source_url == post.url,
        )
        .order_by(started.desc(), queued.desc(), Draft.created_at, Draft.id)
        .limit(1)
    )
    return candidates.one_or_none()


def _check_comment_source(post: ForwardedPost, now: datetime) -> None:
    check_external_freshness(MaterialKind.EXTERNAL, post.published_at, now)
    if post.url is None:
        raise DraftConflict("Перешлите сообщение с публичной ссылкой на оригинал.")


async def get_forwarded_post_for_comment(
    session: AsyncSession, principal: Principal, post_id: UUID, *, now: datetime
) -> ForwardedPost:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    post = await session.get(ForwardedPost, post_id)
    if post is None:
        raise DraftNotFound("Пересылка не найдена")
    _check_comment_source(post, now)
    return post


async def make_forwarded_draft(
    session: AsyncSession,
    principal: Principal,
    post_id: UUID,
    *,
    language: Language,
    text: str,
    title: str | None = None,
    material: ExternalMaterial | None = None,
    image_storage: ImageStorage | None = None,
    require_new: bool = False,
    _material_verified: bool = False,
) -> Draft:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    await lock_forwarded_post(session, post_id)
    post = await session.get(ForwardedPost, post_id, populate_existing=True)
    if post is None:
        raise DraftNotFound("Пересылка не найдена")
    existing = await find_forwarded_draft(session, principal, post)
    if existing is None:
        _check_comment_source(post, utc_now())
        if (
            image_storage is not None
            and post.url is not None
            and await forwarded_source_policy(
                session, post, post.url, operation=SourceOperation.STORE
            )
            is None
        ):
            image_storage = None
    elif require_new or existing.owner_id != principal.actor_id:
        raise ForwardedDraftExists(existing.id)
    return await create_draft(
        session,
        principal,
        language=language,
        title=title,
        text=text,
        request_id=post.id,
        image_storage=image_storage,
        _material_verified=_material_verified,
        origin=DraftOrigin(
            kind=MaterialKind.EXTERNAL,
            source_url=post.url,
            source_name=post.source_name,
            published_at=post.published_at,
            attribution="link",
            material=material or ExternalMaterial(),
        ),
    )


def _post_view(post: ForwardedPost, now: datetime) -> ForwardedPostView:
    deadline = external_expires_at(MaterialKind.EXTERNAL, post.published_at)
    return ForwardedPostView(
        id=post.id,
        url=post.url,
        source_name=post.source_name,
        published_at=post.published_at,
        received_at=post.received_at,
        status=(
            "expired"
            if deadline is not None and deadline <= now
            else "awaiting_comment"
            if post.url is not None
            else "missing_link"
        ),
    )


def build_intake_router(
    sessions: async_sessionmaker[AsyncSession],
    *,
    clock: Clock,
    image_storage: ImageStorage | None,
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/content/inbox/telegram", tags=["content"])

    @asynccontextmanager
    async def editor(
        request: Request, bearer: BearerCredentials, *, mutation: bool = False
    ) -> AsyncIterator[tuple[AsyncSession, Principal]]:
        try:
            async with sessions.begin() as session:
                _, principal = await require_api_session(
                    session, request, bearer, now=as_utc(clock()), mutation=mutation
                )
                yield session, principal
        except AuthorizationError:
            raise HTTPException(403, "Недостаточно полномочий") from None
        except DraftNotFound as error:
            raise HTTPException(404, str(error)) from None
        except DraftConflict as error:
            raise HTTPException(409, str(error)) from None

    @router.get("", summary="Посмотреть пересылки редакторов из Telegram")
    async def forwards(
        request: Request,
        bearer: BearerCredentials,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    ) -> list[ForwardedPostView]:
        from aelev_media_engine.editorial_bot.forward_preparation import read_forward_preparations

        async with editor(request, bearer) as (session, principal):
            posts = await list_forwarded_posts(session, principal, limit=limit, offset=offset)
            now = as_utc(clock())
            states = await read_forward_preparations(session, posts)
            result = []
            for post in posts:
                view = _post_view(post, now)
                if view.status == "awaiting_comment" and post.id in states:
                    view.status = states[post.id]
                result.append(view)
            return result

    @router.post(
        "/{post_id:uuid}/draft",
        status_code=201,
        summary="Создать черновик по пересылке из Telegram",
        openapi_extra=json_request_body(ForwardedDraftInput),
    )
    async def draft_from_forward(
        request: Request, bearer: BearerCredentials, post_id: UUID
    ) -> DraftView:
        async with editor(request, bearer, mutation=True) as (session, principal):
            data = await read_json_request(
                request,
                ForwardedDraftInput,
                invalid_detail="Проверьте комментарий и язык материала",
            )
            draft = await make_forwarded_draft(
                session,
                principal,
                post_id,
                language=data.language,
                text=data.text,
                title=data.title,
                material=data.material(),
                image_storage=image_storage,
            )
            return await _draft_view(session, draft)

    return router
