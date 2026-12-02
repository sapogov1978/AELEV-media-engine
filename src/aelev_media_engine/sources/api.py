import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, JsonValue, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import json_request_body
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Action, AuthorizationError, Principal, authorize
from aelev_media_engine.security.api import BearerCredentials, require_api_session
from aelev_media_engine.security.egress import ExternalRequestError
from aelev_media_engine.source_adapters.contracts import (
    SourceAdapterError,
    SourceRateLimited,
    SourceUnavailable,
)
from aelev_media_engine.source_adapters.github import github_repository_address
from aelev_media_engine.source_sync import (
    normalize_external_address,
    resolve_external_source,
    resolve_github_source,
)
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.schemas import (
    SourceAccess,
    SourceAddress,
    SourceDraft,
    SourceEnabledUpdate,
    SourceKind,
    SourceStatus,
    SourceView,
)
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
    archive_source,
    get_source,
    reconfigure_external_source,
    reconfigure_internal_source,
    register_external_source,
    register_source,
    set_source_enabled,
)

type PageSize = Annotated[int, Query(ge=1, le=100)]
type PageOffset = Annotated[int, Query(ge=0, le=2_147_483_647)]
_MAX_BODY_BYTES = 512 * 1024
_BODY_TIMEOUT = 10
_REPOSITORY_EXAMPLE = "https://github.com/sapogov1978/AELEV-translation-provider"


async def read_source_json[T: BaseModel](request: Request, schema: type[T]) -> T:
    if (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        != "application/json"
    ):
        raise HTTPException(415, "Требуется application/json")
    buffer = bytearray()
    try:
        async with asyncio.timeout(_BODY_TIMEOUT):
            async for chunk in request.stream():
                if len(buffer) + len(chunk) > _MAX_BODY_BYTES:
                    raise HTTPException(413, "Запрос слишком большой")
                buffer.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "Превышено время чтения запроса") from None
    try:
        return schema.model_validate_json(buffer, strict=True)
    except ValidationError:
        raise HTTPException(422, "Некорректный запрос к источнику") from None


def source_view(source: Source) -> SourceView:
    url = source.url
    if source.kind == SourceKind.DEVELOPMENT:
        repository = "/".join(urlsplit(url).path.split("/")[:3])
        url = f"https://github.com{repository}"
    return SourceView(id=source.id, url=url, enabled=source.status == SourceStatus.ACTIVE)


async def _resolve_repository(address: str) -> SourceDraft:
    try:
        owner, name = github_repository_address(address)
    except SourceAdapterError:
        raise HTTPException(422, "Введите адрес публичного репозитория GitHub") from None
    try:
        async with asyncio.timeout(15):
            return await resolve_github_source(owner, name)
    except SourceUnavailable as error:
        raise HTTPException(404, str(error)) from None
    except SourceRateLimited:
        raise HTTPException(503, "Лимит запросов к GitHub исчерпан. Попробуйте позже.") from None
    except TimeoutError:
        raise HTTPException(504, "GitHub не ответил вовремя") from None
    except (SourceAdapterError, ExternalRequestError, ValidationError):
        raise HTTPException(502, "Не удалось проверить репозиторий через GitHub") from None


async def _resolve_external(url: str) -> tuple[str, SourceDraft]:
    try:
        address = normalize_external_address(url)
        return address, await resolve_external_source(address)
    except SourceUnavailable as error:
        raise HTTPException(404, str(error)) from None
    except SourceRateLimited:
        raise HTTPException(503, "Источник ограничил запросы. Попробуйте позже.") from None
    except SourceAdapterError:
        raise HTTPException(
            422, "Укажите адрес доступной страницы, ленты или Telegram-канала"
        ) from None
    except ExternalRequestError as error:
        if error.code in {"invalid_url", "blocked_address", "unsupported_response"}:
            raise HTTPException(422, "Укажите публичный HTTPS-адрес страницы или ленты") from None
        raise HTTPException(502, "Не удалось проверить внешний источник") from None
    except ValidationError:
        raise HTTPException(422, "Некорректные данные источника") from None


def build_source_router(
    sessions: async_sessionmaker[AsyncSession], *, kind: SourceKind
) -> APIRouter:
    internal = kind is SourceKind.DEVELOPMENT
    section = "internal" if internal else "external"
    router = APIRouter(prefix=f"/api/v1/sources/{section}", tags=[f"{section}-sources"])

    @asynccontextmanager
    async def editor(
        request: Request, bearer: BearerCredentials, *, mutation: bool = False
    ) -> AsyncIterator[tuple[AsyncSession, Principal]]:
        try:
            async with sessions.begin() as session:
                _, principal = await require_api_session(
                    session, request, bearer, now=utc_now(), mutation=mutation
                )
                authorize(principal, Action.MANAGE_SOURCES)
                yield session, principal
        except (AuthorizationError, SourcePermissionDenied) as error:
            raise HTTPException(403, str(error)) from None
        except SourceNotFound as error:
            raise HTTPException(404, str(error)) from None
        except SourceConflict as error:
            raise HTTPException(409, str(error)) from None

    @router.get("", summary="Список источников")
    async def list_sources(
        request: Request, bearer: BearerCredentials, limit: PageSize = 100, offset: PageOffset = 0
    ) -> list[SourceView]:
        async with editor(request, bearer) as (session, _):
            sources = await session.scalars(
                select(Source)
                .where(Source.kind == kind, Source.status != SourceStatus.ARCHIVED)
                .order_by(Source.created_at, Source.id)
                .offset(offset)
                .limit(limit)
            )
            return [source_view(source) for source in sources]

    @router.get("/{source_id:uuid}", summary="Получить источник")
    async def show(request: Request, source_id: UUID, bearer: BearerCredentials) -> SourceView:
        async with editor(request, bearer) as (session, _):
            source = await get_source(session, source_id, kind=kind)
            if source.status == SourceStatus.ARCHIVED:
                raise SourceNotFound("Источник не найден")
            return source_view(source)

    examples: dict[str, JsonValue] = (
        {"repository": {"summary": "Репозиторий AELEV", "value": {"url": _REPOSITORY_EXAMPLE}}}
        if internal
        else {
            "page": {"summary": "Веб-страница", "value": {"url": "https://www.w3.org/blog/"}},
            "feed": {"summary": "Лента RSS", "value": {"url": "https://www.w3.org/blog/feed/"}},
            "telegram": {"summary": "Telegram-канал", "value": {"url": "https://t.me/telegram"}},
        }
    )
    address_body = json_request_body(SourceAddress, examples=examples)

    @router.post(
        "",
        status_code=201,
        name="register_repository" if internal else "register",
        summary="Добавить репозиторий" if internal else "Добавить внешний источник",
        openapi_extra=address_body,
    )
    async def register(request: Request, bearer: BearerCredentials) -> SourceView:
        async with editor(request, bearer, mutation=True):
            address = await read_source_json(request, SourceAddress)
        if internal:
            draft = await _resolve_repository(address.url)
        else:
            _, draft = await _resolve_external(address.url)
        async with editor(request, bearer, mutation=True) as (session, principal):
            if internal:
                source = await register_source(
                    session, draft, principal=principal, restore_archived=True
                )
                if source.access != SourceAccess.PUBLIC:
                    source = await reconfigure_internal_source(session, source.id, draft, principal)
            else:
                source = await register_external_source(session, draft, principal)
            return source_view(source)

    @router.patch(
        "/{source_id:uuid}",
        name="update_repository" if internal else "update",
        summary="Обновить адрес источника",
        description="Укажите актуальный адрес этого же источника.",
        openapi_extra=address_body,
    )
    async def update(request: Request, source_id: UUID, bearer: BearerCredentials) -> SourceView:
        async with editor(request, bearer, mutation=True) as (session, _):
            source = await get_source(session, source_id, kind=kind)
            if source.status == SourceStatus.ARCHIVED:
                raise SourceNotFound("Источник не найден")
            version = source.policy_version
            address = await read_source_json(request, SourceAddress)
        if internal:
            draft = await _resolve_repository(address.url)
        else:
            resolved_address, draft = await _resolve_external(address.url)
        async with editor(request, bearer, mutation=True) as (session, principal):
            if internal:
                source = await reconfigure_internal_source(
                    session, source_id, draft, principal, expected_version=version
                )
            else:
                source = await reconfigure_external_source(
                    session, source_id, resolved_address, draft, principal, expected_version=version
                )
            return source_view(source)

    @router.put(
        "/{source_id:uuid}/enabled",
        summary="Включить или выключить источник",
        description="Включение требует подтверждённого доступа.",
        openapi_extra=json_request_body(
            SourceEnabledUpdate,
            examples={
                "enable": {"summary": "Включить", "value": {"enabled": True}},
                "disable": {"summary": "Выключить", "value": {"enabled": False}},
            },
        ),
    )
    async def set_enabled(
        request: Request, source_id: UUID, bearer: BearerCredentials
    ) -> SourceView:
        async with editor(request, bearer, mutation=True) as (session, principal):
            data = await read_source_json(request, SourceEnabledUpdate)
            source = await set_source_enabled(
                session, source_id, data.enabled, principal, kind=kind
            )
            return source_view(source)

    @router.delete("/{source_id:uuid}", status_code=204, summary="Удалить источник")
    async def remove(request: Request, source_id: UUID, bearer: BearerCredentials) -> Response:
        async with editor(request, bearer, mutation=True) as (session, principal):
            await archive_source(session, source_id, principal, kind=kind)
        return Response(status_code=204)

    return router
