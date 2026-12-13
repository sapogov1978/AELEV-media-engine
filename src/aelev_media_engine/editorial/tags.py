from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated
from unicodedata import normalize
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import json_request_body, read_json_request
from aelev_media_engine.editorial.models import Draft, EditorialTag
from aelev_media_engine.editorial.service import DraftConflict, get_draft_for_edit
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import (
    Action,
    AuthorizationError,
    Principal,
    authorize,
    record_audit,
)
from aelev_media_engine.security.api import BearerCredentials, require_api_session

MAX_DRAFT_TAGS = 5


def _canonical_name(value: str) -> str:
    name = normalize("NFC", value.strip().removeprefix("#"))
    if (
        not 1 <= len(name) <= 64
        or not name[0].isalpha()
        or not all(char.isalnum() or char == "_" for char in name)
    ):
        raise ValueError("Введите хештег из букв, цифр и знаков подчёркивания")
    return f"#{name}"


type TagName = Annotated[str, AfterValidator(_canonical_name)]


class TagInput(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: TagName = Field(
        description="Хештег. Начинается с буквы после знака #.",
        examples=["#MarketIntelligence"],
    )


class TagRenameInput(TagInput):
    expected_name: TagName | None = Field(default=None, description="Имя хештега до правки.")


class TagView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str


class TagSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    version: Annotated[int, Field(ge=1, description="Текущая версия черновика.")]
    tags: list[TagName] = Field(
        max_length=MAX_DRAFT_TAGS,
        description="От 2 до 5 разных хештегов из реестра. Пустой список убирает хештеги.",
        examples=[["#SignalDetection", "#Experimentation", "#Validation"]],
    )


async def resolve_tags(session: AsyncSession, names: list[str]) -> list[str]:
    if not names:
        return []
    keys = [name.casefold() for name in names]
    if not 2 <= len(keys) <= MAX_DRAFT_TAGS or len(set(keys)) != len(keys):
        raise HTTPException(422, f"Выберите от 2 до {MAX_DRAFT_TAGS} разных хештегов из реестра")
    rows = await session.scalars(
        select(EditorialTag)
        .where(EditorialTag.name_key.in_(keys))
        .order_by(EditorialTag.name_key)
        .with_for_update(read=True)
    )
    by_key = {tag.name_key: tag.name for tag in rows}
    if len(by_key) != len(keys):
        raise HTTPException(422, "Один из хештегов отсутствует в реестре")
    return [by_key[key] for key in keys]


async def set_draft_tags(
    session: AsyncSession, principal: Principal, draft_id: UUID, choice: TagSelection
) -> Draft:
    draft = await get_draft_for_edit(session, principal, draft_id)
    tags = await resolve_tags(session, choice.tags)
    if draft.version != choice.version:
        if draft.version == choice.version + 1 and draft.tags == tags:
            return draft
        raise DraftConflict("Черновик уже изменился. Обновите версию и повторите запрос.")
    if draft.tags != tags:
        draft.tags = tags
        draft.version += 1
        record_audit(
            session,
            actor_id=principal.actor_id,
            subject_id=draft.id,
            action="publication.tags_selected",
            now=utc_now(),
        )
        await session.flush()
    return draft


async def list_tags(
    session: AsyncSession, *, limit: int | None = None, offset: int = 0
) -> list[EditorialTag]:
    return list(
        await session.scalars(
            select(EditorialTag).order_by(EditorialTag.name_key).offset(offset).limit(limit)
        )
    )


async def get_tag(session: AsyncSession, tag_id: UUID, *, lock: bool = False) -> EditorialTag:
    tag = await session.get(EditorialTag, tag_id, with_for_update=lock, populate_existing=True)
    if tag is None:
        raise HTTPException(404, "Хештег не найден")
    return tag


async def _flush_tag(session: AsyncSession) -> None:
    try:
        await session.flush()
    except IntegrityError as error:
        diagnostics = getattr(error.orig, "diag", None)
        if getattr(diagnostics, "constraint_name", None) != "uq_editorial_tags_name_key":
            raise
        raise HTTPException(409, "Хештег с таким именем уже существует") from None


async def create_tag(session: AsyncSession, principal: Principal, data: TagInput) -> EditorialTag:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    tag = EditorialTag(id=uuid4(), name=data.name, name_key=data.name.casefold())
    session.add(tag)
    record_audit(
        session,
        actor_id=principal.actor_id,
        subject_id=tag.id,
        action="tag.created",
        now=utc_now(),
    )
    await _flush_tag(session)
    return tag


async def rename_tag(
    session: AsyncSession,
    principal: Principal,
    tag_id: UUID,
    data: TagInput,
    *,
    expected_name: str | None = None,
) -> EditorialTag:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    tag = await get_tag(session, tag_id, lock=True)
    if expected_name is not None and tag.name != expected_name:
        raise HTTPException(409, "Хештег изменился. Откройте его снова.")
    if data.name != tag.name:
        tag.name = data.name
        tag.name_key = data.name.casefold()
        record_audit(
            session,
            actor_id=principal.actor_id,
            subject_id=tag.id,
            action="tag.renamed",
            now=utc_now(),
        )
        await _flush_tag(session)
    return tag


async def delete_tag(
    session: AsyncSession,
    principal: Principal,
    tag_id: UUID,
    *,
    expected_name: str | None = None,
) -> None:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    tag = await get_tag(session, tag_id, lock=True)
    if expected_name is not None and tag.name != expected_name:
        raise HTTPException(409, "Хештег изменился. Откройте его снова.")
    await session.delete(tag)
    record_audit(
        session,
        actor_id=principal.actor_id,
        subject_id=tag.id,
        action="tag.deleted",
        now=utc_now(),
    )


def build_tags_router(sessions: async_sessionmaker[AsyncSession]) -> APIRouter:
    router = APIRouter(prefix="/api/v1/tags", tags=["tags"])
    openapi = json_request_body(
        TagInput, examples={"tag": {"value": {"name": "#MarketIntelligence"}}}
    )

    @asynccontextmanager
    async def actor(
        request: Request, bearer: BearerCredentials, *, mutation: bool = False
    ) -> AsyncIterator[tuple[AsyncSession, Principal]]:
        try:
            async with sessions.begin() as session:
                _, principal = await require_api_session(
                    session, request, bearer, now=utc_now(), mutation=mutation
                )
                if mutation:
                    authorize(principal, Action.MANAGE_PUBLICATIONS)
                yield session, principal
        except AuthorizationError as error:
            raise HTTPException(403, str(error)) from None

    @router.get("", summary="Список хештегов")
    async def catalog(request: Request, bearer: BearerCredentials) -> list[TagView]:
        async with actor(request, bearer) as (session, _):
            tags = await list_tags(session)
            return [TagView.model_validate(tag) for tag in tags]

    @router.post("", status_code=201, summary="Добавить хештег", openapi_extra=openapi)
    async def create(request: Request, bearer: BearerCredentials) -> TagView:
        async with actor(request, bearer, mutation=True) as (session, principal):
            data = await read_json_request(request, TagInput, invalid_detail="Укажите имя хештега")
            return TagView.model_validate(await create_tag(session, principal, data))

    @router.get("/{tag_id:uuid}", summary="Открыть хештег")
    async def read(tag_id: UUID, request: Request, bearer: BearerCredentials) -> TagView:
        async with actor(request, bearer) as (session, _):
            return TagView.model_validate(await get_tag(session, tag_id))

    @router.patch(
        "/{tag_id:uuid}",
        summary="Переименовать хештег",
        openapi_extra=json_request_body(TagRenameInput),
    )
    async def rename(tag_id: UUID, request: Request, bearer: BearerCredentials) -> TagView:
        async with actor(request, bearer, mutation=True) as (session, principal):
            data = await read_json_request(
                request, TagRenameInput, invalid_detail="Укажите имя хештега"
            )
            return TagView.model_validate(
                await rename_tag(session, principal, tag_id, data, expected_name=data.expected_name)
            )

    @router.delete("/{tag_id:uuid}", status_code=204, summary="Удалить хештег")
    async def remove(
        tag_id: UUID,
        request: Request,
        bearer: BearerCredentials,
        expected_name: TagName | None = None,
    ) -> Response:
        async with actor(request, bearer, mutation=True) as (session, principal):
            await delete_tag(session, principal, tag_id, expected_name=expected_name)
        return Response(status_code=204)

    return router
