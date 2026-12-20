from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    ValidationError,
    field_validator,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import (
    PAGE_RESPONSES,
    RequestedTotal,
    json_request_body,
    read_json_request,
)
from aelev_media_engine.editorial.image_api import DraftImageView, image_view
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.editorial.images import get_draft_image
from aelev_media_engine.editorial.journal import JournalDecision, SelectionEntry, selection_log
from aelev_media_engine.editorial.material_policy import (
    ReleaseLanguagesInput,
    available_release_languages,
    release_languages,
)
from aelev_media_engine.editorial.material_probe import inspect_material
from aelev_media_engine.editorial.models import (
    Draft,
    DraftRevision,
    Language,
    MaterialKind,
    MaterialLanguage,
)
from aelev_media_engine.editorial.queues import (
    DevelopmentQueue,
    ExternalQueue,
    read_development_queue,
    read_external_queue,
)
from aelev_media_engine.editorial.review import set_release_languages
from aelev_media_engine.editorial.review_presence import (
    ReviewPresence,
    ReviewSession,
    end_review_session,
    list_review_presence,
    start_review_session,
)
from aelev_media_engine.editorial.selection_models import CandidateDecision
from aelev_media_engine.editorial.service import (
    MAX_DRAFT_TITLE,
    DraftConflict,
    DraftEdit,
    DraftNotFound,
    DraftOrigin,
    ExternalMaterial,
    can_edit_draft,
    configure_material,
    create_draft,
    current_revisions,
    delete_draft,
    draft_release_states,
    edit_draft,
    get_draft,
    list_draft_edits,
    list_drafts,
    replay_sourced_draft,
    request_editor_review,
)
from aelev_media_engine.editorial.tags import MAX_DRAFT_TAGS, TagSelection, set_draft_tags
from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.security.access import (
    Action,
    AuthorizationError,
    Principal,
    authorize,
    permits,
)
from aelev_media_engine.security.api import BearerCredentials, require_api_session
from aelev_media_engine.sources.editorial import (
    InboxSource,
    decide_external_candidate,
    external_inbox_sources,
    get_editorial_source,
    list_editorial_sources,
)
from aelev_media_engine.sources.schemas import Label, SourceKind, WebURL
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
)

type PageSize = Annotated[int, Query(ge=1, le=100)]
type PageOffset = Annotated[int, Query(ge=0, le=2_147_483_647)]
type RequestKey = Annotated[UUID | None, Header(alias="Idempotency-Key", include_in_schema=False)]
type DraftTitle = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_DRAFT_TITLE)
]
type DraftText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100_000)
]
type ReaderImpact = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
]
type Attribution = Literal["link", "forward"]
_INVALID_REQUEST = "Некорректный запрос к редакционному материалу"


def _tag_selection_error(error: ValidationError) -> str:
    for issue in error.errors(include_input=False, include_context=False, include_url=False):
        if issue["loc"] == ("tags",) and issue["type"] == "too_long":
            return f"Можно выбрать не более {MAX_DRAFT_TAGS} хештегов. Снимите лишние отметки."
    return _INVALID_REQUEST


class DraftTextInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    title: DraftTitle | None = Field(
        default=None, title="Заголовок", description="Заголовок будущей публикации."
    )
    text: DraftText


class TextInput(DraftTextInput):
    language: Language = Field(description="Язык заголовка и текста, написанных редактором.")


class OwnPostInput(DraftTextInput):
    language: Language | None = Field(
        default=None, description="Язык текста. По умолчанию основной."
    )
    author_approved: StrictBool = Field(
        default=False, description="Запускать проверку фактов собственного поста по запросу."
    )


class MaterialInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    article_url: WebURL | None = Field(
        default=None, description="Прямая ссылка на статью, если исходное сообщение её рекомендует."
    )
    material_language: MaterialLanguage | None = Field(
        default=None,
        description="Язык статьи или исходного сообщения. Приложение определяет его при пропуске.",
    )
    release_languages: tuple[Language, ...] | None = Field(
        default=None,
        min_length=1,
        description="Языки выпуска. По умолчанию приложение использует все допустимые языки.",
    )

    def material(self) -> ExternalMaterial:
        return ExternalMaterial(self.article_url, self.material_language, self.release_languages)


class MaterialUpdate(MaterialInput):
    version: Annotated[int, Field(ge=1)]


class SourceDetails(BaseModel):
    article_url: str | None
    material_language: MaterialLanguage | None


class ExternalInput(TextInput, MaterialInput):
    text: DraftText = Field(description="Комментарий о том, что в материале стоит внимания.")
    url: WebURL
    source_name: Label | None = None
    published_at: AwareDatetime | None = None


class FromSourceInput(TextInput, MaterialInput):
    source_revision_id: UUID
    reader_impact: ReaderImpact | None = Field(
        default=None, description="Что стало возможным и почему это важно для разработки."
    )
    attribution: Literal["link"] = Field(default="link", description="Ссылка на оригинал.")


class EditInput(TextInput):
    title: DraftTitle | None = Field(
        default=None,
        title="Заголовок",
        description="Если поле пропущено, текущий заголовок сохраняется. null удаляет его.",
    )
    version: Annotated[int, Field(ge=1)]


class ReviewSessionInput(BaseModel):
    workspace_id: UUID


class DraftSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: MaterialKind
    language: Language
    title: str | None = None
    version: int
    tags: list[str]
    source_revision_id: UUID | None
    source_url: str | None
    article_url: str | None
    material_language: MaterialLanguage | None
    release_languages: tuple[Language, ...] = ()
    source_name: str | None
    published_at: datetime | None
    reader_impact: str | None
    attribution: Attribution | None
    created_at: datetime
    archived_at: datetime | None
    editor_requested_at: datetime | None
    can_delete: bool = Field(
        False, description="Роль и состояние выпуска допускают удаление черновика."
    )

    @field_validator("release_languages", mode="before")
    @classmethod
    def default_release_languages(cls, value: object) -> object:
        return () if value is None else value


class RevisionView(BaseModel):
    id: UUID
    language: Language
    number: int
    title: str | None
    text: str
    original_revision_id: UUID | None
    translation_provider: str | None
    created_at: datetime
    stale: bool


class DraftView(DraftSummary):
    image: DraftImageView | None
    author_approved: bool
    revisions: list[RevisionView]
    available_release_languages: tuple[Language, ...]
    has_release_approval: bool
    can_edit: bool = Field(description="Пользователь может изменить этот черновик.")


class InboxItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: SourceKind
    url: str
    source_name: str
    published_at: datetime | None
    expires_at: datetime | None
    can_forward: bool
    published_day: date | None = None
    original_title: str | None = None
    original_text: str | None = None
    article_url: str | None = None
    article_title: str | None = None
    article_text: str | None = None
    preparation_stage: str | None = None
    preparation_feedback: str | None = None
    selection_reason: str | None = Field(
        description="Результат обработки оригинала или причина прежней рекомендации."
    )
    candidate_status: Literal["pending", "accepted"] | None = Field(
        description="Ожидается решение редактора или подготовка разрешена."
    )


class CandidateDecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    brief: str | None = Field(
        default=None,
        min_length=1,
        max_length=1500,
        pattern=r"\S",
        description="Новый замысел после исчерпания попыток.",
    )
    decision: CandidateDecision = Field(
        description="accepted — согласовать оригинал и запустить подготовку, rejected — отклонить."
    )


class CandidateDecisionView(BaseModel):
    revision_id: UUID
    decision: CandidateDecision
    editor_id: UUID
    decided_at: datetime


def _revision_view(revision: DraftRevision, original_id: UUID) -> RevisionView:
    return RevisionView(
        id=revision.id,
        language=Language(revision.language),
        number=revision.number,
        title=revision.title,
        text=revision.text,
        original_revision_id=revision.original_revision_id,
        translation_provider=revision.translation_provider,
        created_at=as_utc(revision.created_at),
        stale=revision.original_revision_id not in (None, original_id),
    )


async def _draft_view(session: AsyncSession, draft: Draft, principal: Principal) -> DraftView:
    revisions = await current_revisions(session, draft.id)
    original = next(item for item in revisions if item.language == draft.language)
    image = await get_draft_image(session, draft.id)
    release = (await draft_release_states(session, [draft]))[draft.id]
    return DraftView(
        image=image_view(image) if image is not None else None,
        author_approved=draft.author_approved,
        available_release_languages=available_release_languages(draft),
        has_release_approval=release.has_release_approval,
        can_edit=draft.archived_at is None and await can_edit_draft(session, principal, draft),
        **DraftSummary.model_validate(draft)
        .model_copy(
            update={
                "title": original.title,
                "release_languages": release_languages(draft),
                "can_delete": permits(principal, Action.CREATE_CONTENT)
                and release.deletion_blocker is None,
            }
        )
        .model_dump(),
        revisions=[
            _revision_view(item, original.id)
            for item in revisions
            if item.id == original.id or item.original_revision_id == original.id
        ],
    )


def build_editorial_router(
    sessions: async_sessionmaker[AsyncSession], image_storage: ImageStorage | None = None
) -> APIRouter:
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

    @router.get(
        "/selection-journal",
        summary="Проверить решения автоматического отбора",
        responses=PAGE_RESPONSES,
    )
    async def journal(
        request: Request,
        bearer: BearerCredentials,
        report_total: RequestedTotal,
        kind: SourceKind,
        decision: JournalDecision | None = None,
        source: Annotated[str | None, Query(max_length=300)] = None,
        limit: PageSize = 30,
        offset: PageOffset = 0,
    ) -> list[SelectionEntry]:
        async with actor(request, bearer) as (session, principal):
            authorize(principal, Action.MANAGE_SOURCES)
            return await selection_log(session, kind, decision, source, limit, offset, report_total)

    @router.get("", summary="Список черновиков и согласованных постов", responses=PAGE_RESPONSES)
    async def drafts(
        request: Request,
        bearer: BearerCredentials,
        report_total: RequestedTotal,
        limit: PageSize = 30,
        offset: PageOffset = 0,
        search: Annotated[str | None, Query(max_length=120)] = None,
        source_group: Annotated[
            Literal["internal", "external", "own"] | None,
            Query(description="Новости разработки, внешние материалы или собственные посты."),
        ] = None,
        release_approved: Annotated[
            bool | None, Query(description="Есть согласование выпуска для текущей версии поста.")
        ] = None,
        archived: Annotated[bool, Query(description="Показать посты из архива.")] = False,
    ) -> list[DraftSummary]:
        async with actor(request, bearer) as (session, principal):
            drafts = await list_drafts(
                session,
                principal,
                limit=limit,
                offset=offset,
                report_total=report_total,
                search=search,
                source_group=source_group,
                release_approved=release_approved,
                archived=archived,
            )
            allowed = permits(principal, Action.CREATE_CONTENT)
            states = (
                await draft_release_states(session, [draft for draft, _ in drafts])
                if allowed
                else {}
            )
            return [
                DraftSummary.model_validate(draft).model_copy(
                    update={
                        "title": title,
                        "release_languages": release_languages(draft),
                        "can_delete": allowed and states[draft.id].deletion_blocker is None,
                    }
                )
                for draft, title in drafts
            ]

    @router.get("/review-sessions", summary="Кто просматривает черновики")
    async def review_sessions(
        request: Request,
        bearer: BearerCredentials,
        draft_id: Annotated[list[UUID], Query(max_length=100)],
    ) -> list[ReviewPresence]:
        async with actor(request, bearer) as (session, principal):
            return await list_review_presence(session, principal, draft_id)

    @router.put("/{draft_id:uuid}/review-session", summary="Начать или продлить обзор черновика")
    async def claim_review_session(
        draft_id: UUID, data: ReviewSessionInput, request: Request, bearer: BearerCredentials
    ) -> ReviewSession:
        async with actor(request, bearer, mutation=True) as (session, principal):
            return await start_review_session(session, principal, draft_id, data.workspace_id)

    @router.delete(
        "/{draft_id:uuid}/review-session", status_code=204, summary="Завершить обзор черновика"
    )
    async def release_review_session(
        draft_id: UUID, workspace_id: UUID, request: Request, bearer: BearerCredentials
    ) -> None:
        async with actor(request, bearer, mutation=True) as (session, principal):
            await end_review_session(session, principal, draft_id, workspace_id)

    @router.put(
        "/{draft_id:uuid}/editor-review-request",
        summary="Передать черновик редактору",
        description="Черновик поднимается в списке и освобождается для работы редактора.",
    )
    async def handoff(
        draft_id: UUID,
        request: Request,
        bearer: BearerCredentials,
        version: Annotated[int, Query(ge=1)],
    ) -> DraftView:
        async with actor(request, bearer, mutation=True) as (session, principal):
            draft = await request_editor_review(session, principal, draft_id, version=version)
            return await _draft_view(session, draft, principal)

    @router.post(
        "",
        status_code=201,
        summary="Создать собственный пост",
        openapi_extra=json_request_body(
            OwnPostInput,
            examples={
                "post": {
                    "summary": "Исходный текст",
                    "value": {
                        "language": "ru",
                        "title": "Методы исследования рынка",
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
            data = await read_json_request(request, OwnPostInput, invalid_detail=_INVALID_REQUEST)
            draft = await create_draft(
                session,
                principal,
                language=data.language,
                title=data.title,
                text=data.text,
                origin=DraftOrigin(kind=MaterialKind.OWN),
                author_approved=data.author_approved,
                request_id=request_key or uuid4(),
            )
            return await _draft_view(session, draft, principal)

    @router.post(
        "/external",
        status_code=201,
        summary="Добавить ссылку с комментарием",
        openapi_extra=json_request_body(
            ExternalInput,
            examples={
                "recommendation": {
                    "summary": "Рекомендация по теме редакции",
                    "value": {
                        "url": "https://example.org/order-book-replay",
                        "language": "ru",
                        "title": "Как проверить симулятор биржевого стакана",
                        "text": (
                            "Разбор пригодится тем, кто проверяет стратегии на истории. "
                            "Автор показывает, как порядок заявок влияет на результат теста."
                        ),
                    },
                }
            },
        ),
    )
    async def editor_link(
        request: Request, bearer: BearerCredentials, request_key: RequestKey = None
    ) -> DraftView:
        async with actor(request, bearer, mutation=True) as (session, principal):
            authorize(principal, Action.PROCESS_INBOX)
            data = await read_json_request(request, ExternalInput, invalid_detail=_INVALID_REQUEST)
            draft = await create_draft(
                session,
                principal,
                language=data.language,
                title=data.title,
                text=data.text,
                request_id=request_key or uuid4(),
                image_storage=image_storage,
                origin=DraftOrigin(
                    kind=MaterialKind.EXTERNAL,
                    source_url=data.url,
                    source_name=data.source_name,
                    published_at=data.published_at,
                    attribution="link",
                    material=data.material(),
                ),
            )
            return await _draft_view(session, draft, principal)

    @router.get(
        "/development",
        summary="Очередь новостей разработки",
        description="Показывает ход подготовки, порядок выпуска и первую запись в очереди.",
    )
    async def development_queue(
        request: Request,
        bearer: BearerCredentials,
        limit: PageSize = 30,
        offset: PageOffset = 0,
    ) -> DevelopmentQueue:
        async with actor(request, bearer) as (session, principal):
            return await read_development_queue(session, principal, limit=limit, offset=offset)

    @router.get(
        "/external",
        summary="Очередь внешних материалов",
        description="Показывает кандидатов, черновики, срок актуальности и суточный лимит.",
    )
    async def external_queue(
        request: Request,
        bearer: BearerCredentials,
        limit: PageSize = 30,
        offset: PageOffset = 0,
    ) -> ExternalQueue:
        async with actor(request, bearer) as (session, principal):
            return await read_external_queue(session, principal, limit=limit, offset=offset)

    @router.get("/inbox/sources", summary="Число видимых внешних оригиналов по источникам")
    async def inbox_sources(request: Request, bearer: BearerCredentials) -> list[InboxSource]:
        async with actor(request, bearer) as (session, principal):
            authorize(principal, Action.PROCESS_INBOX)
            return await external_inbox_sources(session)

    @router.get("/inbox", summary="Кандидаты из источников", responses=PAGE_RESPONSES)
    async def inbox(
        request: Request,
        bearer: BearerCredentials,
        report_total: RequestedTotal,
        limit: PageSize = 30,
        offset: PageOffset = 0,
        kind: SourceKind | None = None,
        source_id: UUID | None = None,
        view: Annotated[Literal["editorial"], Query(include_in_schema=False)] = "editorial",
    ) -> list[InboxItem]:
        async with actor(request, bearer) as (session, principal):
            authorize(principal, Action.PROCESS_INBOX)
            rows = await list_editorial_sources(
                session,
                limit=limit,
                offset=offset,
                report_total=report_total,
                kind=kind,
                source_id=source_id,
                with_original=True,
            )
            return [InboxItem.model_validate(item) for item in rows]

    @router.put(
        "/inbox/{source_revision_id:uuid}/decision",
        summary="Согласовать оригинал для подготовки поста или отклонить его",
        openapi_extra=json_request_body(
            CandidateDecisionInput, examples={"accept": {"value": {"decision": "accepted"}}}
        ),
    )
    async def review_candidate(
        request: Request, bearer: BearerCredentials, source_revision_id: UUID
    ) -> CandidateDecisionView:
        async with actor(request, bearer, mutation=True) as (session, principal):
            data = await read_json_request(
                request, CandidateDecisionInput, invalid_detail="Выберите решение по кандидату"
            )
            decision = await decide_external_candidate(
                session,
                principal,
                source_revision_id,
                data.decision,
                brief=data.brief.strip() if data.brief else None,
            )
            return CandidateDecisionView(
                revision_id=decision.revision_id,
                decision=decision.decision,
                editor_id=decision.editor_id,
                decided_at=as_utc(decision.decided_at),
            )

    @router.post(
        "/from-source",
        status_code=201,
        summary="Подготовить черновик по материалу из источника",
        description=(
            "Оператор или редактор принимает отобранный материал в работу. "
            "Для внешнего материала объясните, что в нём стоит внимания читателя. "
            "Приложение добавляет ссылку на оригинал."
        ),
        openapi_extra=json_request_body(FromSourceInput),
    )
    async def from_source(
        request: Request, bearer: BearerCredentials, request_key: RequestKey = None
    ) -> DraftView:
        async with actor(request, bearer, mutation=True) as (session, principal):
            authorize(principal, Action.PROCESS_INBOX)
            data = await read_json_request(
                request,
                FromSourceInput,
                invalid_detail="Проверьте запрос. Допустимое значение поля attribution — link.",
            )
            if request_key is not None:
                previous = await replay_sourced_draft(
                    session,
                    principal,
                    request_id=request_key,
                    language=data.language,
                    title=data.title,
                    text=data.text,
                    revision_id=data.source_revision_id,
                    reader_impact=data.reader_impact,
                    attribution=data.attribution,
                    material=data.material(),
                )
                if previous is not None:
                    return await _draft_view(session, previous, principal)
            item = await get_editorial_source(session, data.source_revision_id)
            development = item.kind is SourceKind.DEVELOPMENT
            if development and data.reader_impact is None:
                raise HTTPException(422, "Опишите, что изменилось для пользователя или команды")
            if not development and data.reader_impact is not None:
                raise HTTPException(422, "Для внешнего материала напишите комментарий в text")
            draft = await create_draft(
                session,
                principal,
                language=data.language,
                title=data.title,
                text=data.text,
                request_id=request_key or uuid4(),
                image_storage=image_storage,
                origin=DraftOrigin(
                    kind=MaterialKind.DEVELOPMENT if development else MaterialKind.EXTERNAL,
                    source_revision_id=item.id,
                    source_url=item.url,
                    source_name=item.source_name,
                    published_at=item.published_at,
                    reader_impact=data.reader_impact,
                    attribution=None if development else data.attribution,
                    material=data.material(),
                ),
            )
            return await _draft_view(session, draft, principal)

    @router.get(
        "/{draft_id:uuid}/edit-history",
        summary="Посмотреть историю правок поста",
        description="Возвращает время и логин пользователя для каждого ручного сохранения текста.",
        responses=PAGE_RESPONSES,
    )
    async def edit_history(
        draft_id: UUID,
        request: Request,
        bearer: BearerCredentials,
        report_total: RequestedTotal,
        limit: PageSize = 30,
        offset: PageOffset = 0,
    ) -> list[DraftEdit]:
        async with actor(request, bearer) as (session, principal):
            return await list_draft_edits(
                session, principal, draft_id, limit=limit, offset=offset, report_total=report_total
            )

    @router.get("/{draft_id:uuid}/source-details", summary="Определить статью и язык оригинала")
    async def source_details(
        request: Request, bearer: BearerCredentials, draft_id: UUID
    ) -> SourceDetails:
        async with actor(request, bearer) as (session, principal):
            draft = await get_draft(session, principal, draft_id, lock=False)
            source_url, article, language = (
                draft.source_url,
                draft.article_url,
                draft.material_language,
            )
            if draft.kind is not MaterialKind.EXTERNAL or not source_url:
                return SourceDetails(article_url=article, material_language=language)
        if article is not None and language is not None:
            return SourceDetails(article_url=article, material_language=language)
        discovered, detected = await inspect_material(source_url, article)
        if discovered is not None and discovered != article:
            return SourceDetails(article_url=discovered, material_language=detected)
        return SourceDetails(article_url=article, material_language=detected or language)

    @router.put("/{draft_id:uuid}/release-languages", summary="Выбрать языки публикации")
    async def change_release_languages(
        request: Request, bearer: BearerCredentials, draft_id: UUID, data: ReleaseLanguagesInput
    ) -> DraftView:
        async with actor(request, bearer, mutation=True) as (session, principal):
            draft = await set_release_languages(
                session, principal, draft_id, version=data.version, selected=data.languages
            )
            return await _draft_view(session, draft, principal)

    @router.put(
        "/{draft_id:uuid}/material",
        summary="Подтвердить язык материала и выбрать языки выпуска",
        openapi_extra=json_request_body(
            MaterialUpdate,
            examples={"russian_article": {"value": {"version": 1, "material_language": "ru"}}},
        ),
    )
    async def set_material(
        request: Request, bearer: BearerCredentials, draft_id: UUID
    ) -> DraftView:
        async with actor(request, bearer, mutation=True) as (session, principal):
            data = await read_json_request(request, MaterialUpdate, invalid_detail=_INVALID_REQUEST)
            draft = await configure_material(
                session,
                principal,
                draft_id,
                expected_version=data.version,
                material=data.material(),
            )
            return await _draft_view(session, draft, principal)

    @router.put(
        "/{draft_id:uuid}/tags",
        summary="Выбрать хештеги публикации",
        openapi_extra=json_request_body(
            TagSelection,
            examples={
                "tags": {"value": {"version": 1, "tags": ["#SignalDetection", "#Validation"]}}
            },
        ),
    )
    async def select_tags(draft_id: UUID, request: Request, bearer: BearerCredentials) -> DraftView:
        async with actor(request, bearer, mutation=True) as (session, principal):
            choice = await read_json_request(
                request, TagSelection, invalid_detail=_tag_selection_error
            )
            draft = await set_draft_tags(session, principal, draft_id, choice)
            return await _draft_view(session, draft, principal)

    @router.delete(
        "/{draft_id:uuid}",
        status_code=204,
        summary="Удалить черновик поста",
        description=(
            "Редактор или администратор удаляет черновик без архивирования. "
            "Прежние публикации сохраняются."
        ),
    )
    async def remove_draft(
        draft_id: UUID,
        version: Annotated[int, Query(ge=1, description="Текущая версия черновика")],
        request: Request,
        bearer: BearerCredentials,
    ) -> None:
        async with actor(request, bearer, mutation=True) as (session, principal):
            await delete_draft(session, principal, draft_id, version=version)

    @router.get("/{draft_id:uuid}", summary="Открыть черновик")
    async def show_draft(request: Request, draft_id: UUID, bearer: BearerCredentials) -> DraftView:
        async with actor(request, bearer) as (session, principal):
            draft = await get_draft(session, principal, draft_id)
            return await _draft_view(session, draft, principal)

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
                title=data.title,
                text=data.text,
                replace_title="title" in data.model_fields_set,
            )
            return await _draft_view(session, draft, principal)

    return router
