from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import json_request_body, read_json_request
from aelev_media_engine.editorial.models import Draft, DraftRevision, Language, MaterialKind
from aelev_media_engine.editorial.service import (
    DraftConflict,
    DraftNotFound,
    DraftOrigin,
    create_draft,
    current_revisions,
    edit_draft,
    get_draft,
    list_drafts,
    list_revisions,
    replay_sourced_draft,
    request_translations,
)
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Action, AuthorizationError, Principal, authorize
from aelev_media_engine.security.api import BearerCredentials, require_api_session
from aelev_media_engine.sources.editorial import get_editorial_source, list_editorial_sources
from aelev_media_engine.sources.schemas import Label, SourceKind, WebURL
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
)

type PageSize = Annotated[int, Query(ge=1, le=100)]
type PageOffset = Annotated[int, Query(ge=0, le=2_147_483_647)]
type RequestKey = Annotated[UUID | None, Header(alias="Idempotency-Key")]
type DraftText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100_000)
]
type ReaderImpact = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
]
type Attribution = Literal["link", "forward"]
_INVALID_REQUEST = "Некорректный запрос к редакционному материалу"


class TextInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    language: Language
    text: DraftText


class ExternalInput(TextInput):
    url: WebURL
    source_name: Label | None = None
    published_at: AwareDatetime | None = None


class FromSourceInput(TextInput):
    source_revision_id: UUID
    reader_impact: ReaderImpact | None = Field(
        default=None, description="Что стало возможным и почему это важно для разработки AELEV."
    )
    attribution: Attribution = "link"


class EditInput(TextInput):
    version: Annotated[int, Field(ge=1)]


class TranslationsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    version: Annotated[int, Field(ge=1, description="Текущая версия из ответа черновика.")]


class TranslationTasks(BaseModel):
    job_ids: list[UUID]


class DraftSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: MaterialKind
    language: Language
    version: int
    source_revision_id: UUID | None
    source_url: str | None
    source_name: str | None
    published_at: datetime | None
    reader_impact: str | None
    attribution: Attribution | None
    created_at: datetime


class RevisionView(BaseModel):
    id: UUID
    language: Language
    number: int
    text: str
    original_revision_id: UUID | None
    translation_provider: str | None
    created_at: datetime
    stale: bool


class DraftView(DraftSummary):
    revisions: list[RevisionView]


class InboxItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: SourceKind
    url: str
    source_name: str
    published_at: datetime | None
    expires_at: datetime | None
    can_forward: bool


def _revision_view(revision: DraftRevision, original_id: UUID) -> RevisionView:
    return RevisionView(
        id=revision.id,
        language=Language(revision.language),
        number=revision.number,
        text=revision.text,
        original_revision_id=revision.original_revision_id,
        translation_provider=revision.translation_provider,
        created_at=revision.created_at,
        stale=revision.original_revision_id not in (None, original_id),
    )


async def _draft_view(session: AsyncSession, draft: Draft) -> DraftView:
    revisions = await current_revisions(session, draft.id)
    original_id = next(item.id for item in revisions if item.language == draft.language)
    return DraftView(
        **DraftSummary.model_validate(draft).model_dump(),
        revisions=[_revision_view(item, original_id) for item in revisions],
    )


def build_editorial_router(sessions: async_sessionmaker[AsyncSession]) -> APIRouter:
    router = APIRouter(prefix="/api/v1/content", tags=["content"])

    @asynccontextmanager
    async def actor(
        request: Request, bearer: BearerCredentials, *, mutation: bool = False
    ) -> AsyncIterator[tuple[AsyncSession, Principal]]:
        try:
            async with sessions.begin() as session:
                _, principal = await require_api_session(
                    session, request, bearer, now=utc_now(), mutation=mutation
                )
                yield session, principal
        except (AuthorizationError, SourcePermissionDenied) as error:
            raise HTTPException(403, str(error)) from None
        except (DraftConflict, SourceConflict) as error:
            raise HTTPException(409, str(error)) from None
        except (DraftNotFound, SourceNotFound) as error:
            raise HTTPException(404, str(error)) from None

    @router.get("", summary="Список черновиков")
    async def drafts(
        request: Request, bearer: BearerCredentials, limit: PageSize = 30, offset: PageOffset = 0
    ) -> list[DraftSummary]:
        async with actor(request, bearer) as (session, principal):
            drafts = await list_drafts(session, principal, limit=limit, offset=offset)
            return [DraftSummary.model_validate(draft) for draft in drafts]

    @router.post(
        "",
        status_code=201,
        summary="Создать собственный пост",
        openapi_extra=json_request_body(
            TextInput,
            examples={
                "post": {
                    "summary": "Исходный текст",
                    "value": {
                        "language": "ru",
                        "text": "Готовим открытый разбор методов исследования рынка.",
                    },
                }
            },
        ),
    )
    async def own_post(
        request: Request, bearer: BearerCredentials, request_key: RequestKey = None
    ) -> DraftView:
        async with actor(request, bearer, mutation=True) as (session, principal):
            data = await read_json_request(request, TextInput, invalid_detail=_INVALID_REQUEST)
            draft = await create_draft(
                session,
                principal,
                language=data.language,
                text=data.text,
                origin=DraftOrigin(kind=MaterialKind.OWN),
                request_id=request_key or uuid4(),
            )
            return await _draft_view(session, draft)

    @router.post(
        "/external",
        status_code=201,
        summary="Добавить ссылку с комментарием",
        openapi_extra=json_request_body(ExternalInput),
    )
    async def editor_link(
        request: Request, bearer: BearerCredentials, request_key: RequestKey = None
    ) -> DraftView:
        async with actor(request, bearer, mutation=True) as (session, principal):
            authorize(principal, Action.MANAGE_SOURCES)
            data = await read_json_request(request, ExternalInput, invalid_detail=_INVALID_REQUEST)
            draft = await create_draft(
                session,
                principal,
                language=data.language,
                text=data.text,
                request_id=request_key or uuid4(),
                origin=DraftOrigin(
                    kind=MaterialKind.EXTERNAL,
                    source_url=data.url,
                    source_name=data.source_name,
                    published_at=data.published_at,
                    attribution="link",
                ),
            )
            return await _draft_view(session, draft)

    @router.get("/inbox", summary="Материалы из источников для разбора")
    async def inbox(
        request: Request, bearer: BearerCredentials, limit: PageSize = 30, offset: PageOffset = 0
    ) -> list[InboxItem]:
        async with actor(request, bearer) as (session, principal):
            authorize(principal, Action.MANAGE_SOURCES)
            rows = await list_editorial_sources(session, limit=limit, offset=offset)
            return [InboxItem.model_validate(item) for item in rows]

    @router.post(
        "/from-source",
        status_code=201,
        summary="Подготовить черновик по материалу из источника",
        openapi_extra=json_request_body(FromSourceInput),
    )
    async def from_source(
        request: Request, bearer: BearerCredentials, request_key: RequestKey = None
    ) -> DraftView:
        async with actor(request, bearer, mutation=True) as (session, principal):
            authorize(principal, Action.MANAGE_SOURCES)
            data = await read_json_request(
                request, FromSourceInput, invalid_detail=_INVALID_REQUEST
            )
            if request_key is not None:
                previous = await replay_sourced_draft(
                    session,
                    principal,
                    request_id=request_key,
                    language=data.language,
                    text=data.text,
                    revision_id=data.source_revision_id,
                    reader_impact=data.reader_impact,
                    attribution=data.attribution,
                )
                if previous is not None:
                    return await _draft_view(session, previous)
            item = await get_editorial_source(session, data.source_revision_id)
            development = item.kind is SourceKind.DEVELOPMENT
            if development and data.reader_impact is None:
                raise HTTPException(
                    422, "Опишите, что изменилось для пользователя или команды AELEV"
                )
            if data.attribution == "forward" and not item.can_forward:
                raise HTTPException(422, "Для этого материала выберите ссылку на оригинал")
            if not development and data.reader_impact is not None:
                raise HTTPException(422, "Для внешнего материала напишите комментарий в text")
            draft = await create_draft(
                session,
                principal,
                language=data.language,
                text=data.text,
                request_id=request_key or uuid4(),
                origin=DraftOrigin(
                    kind=MaterialKind.DEVELOPMENT if development else MaterialKind.EXTERNAL,
                    source_revision_id=item.id,
                    source_url=item.url,
                    source_name=item.source_name,
                    published_at=item.published_at,
                    reader_impact=data.reader_impact,
                    attribution=None if development else data.attribution,
                ),
            )
            return await _draft_view(session, draft)

    @router.get("/{draft_id:uuid}", summary="Открыть черновик")
    async def show_draft(request: Request, draft_id: UUID, bearer: BearerCredentials) -> DraftView:
        async with actor(request, bearer) as (session, principal):
            draft = await get_draft(session, principal, draft_id)
            return await _draft_view(session, draft)

    @router.patch(
        "/{draft_id:uuid}",
        summary="Сохранить новую версию текста",
        openapi_extra=json_request_body(EditInput),
    )
    async def save_revision(
        request: Request, draft_id: UUID, bearer: BearerCredentials
    ) -> DraftView:
        async with actor(request, bearer, mutation=True) as (session, principal):
            data = await read_json_request(request, EditInput, invalid_detail=_INVALID_REQUEST)
            draft = await edit_draft(
                session,
                principal,
                draft_id,
                expected_version=data.version,
                language=data.language,
                text=data.text,
            )
            return await _draft_view(session, draft)

    @router.post(
        "/{draft_id:uuid}/translations",
        status_code=202,
        summary="Подготовить отсутствующие переводы",
        openapi_extra=json_request_body(TranslationsInput),
    )
    async def prepare_translations(
        request: Request, draft_id: UUID, bearer: BearerCredentials
    ) -> TranslationTasks:
        async with actor(request, bearer, mutation=True) as (session, principal):
            data = await read_json_request(
                request, TranslationsInput, invalid_detail=_INVALID_REQUEST
            )
            jobs = await request_translations(
                session, principal, draft_id, expected_version=data.version, request_id=uuid4()
            )
            return TranslationTasks(job_ids=[job.id for job in jobs])

    @router.get("/{draft_id:uuid}/revisions", summary="История версий текста")
    async def history(
        request: Request,
        draft_id: UUID,
        bearer: BearerCredentials,
        limit: PageSize = 30,
        offset: PageOffset = 0,
    ) -> list[RevisionView]:
        async with actor(request, bearer) as (session, principal):
            draft = await get_draft(session, principal, draft_id)
            current = await current_revisions(session, draft_id)
            original_id = next(item.id for item in current if item.language == draft.language)
            revisions = await list_revisions(
                session, principal, draft_id, limit=limit, offset=offset
            )
            return [_revision_view(item, original_id) for item in revisions]

    return router
