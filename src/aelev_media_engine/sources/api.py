import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from math import ceil
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import JsonValue, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import json_request_body, read_json_request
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
_INVALID_REQUEST = "Некорректный запрос к источнику"
_REPOSITORY_EXAMPLE = "https://github.com/sapogov1978/AELEV-translation-provider"


def source_view(source: Source) -> SourceView:
    url = source.url
    if source.kind == SourceKind.DEVELOPMENT:
        repository = "/".join(urlsplit(url).path.split("/")[:3])
        url = f"https://github.com{repository}"
    return SourceView(id=source.id, url=url, enabled=source.status == SourceStatus.ACTIVE)


def _repository_coordinates(address: str) -> tuple[str, str]:
    try:
        return github_repository_address(address)
    except SourceAdapterError:
        raise HTTPException(422, "Введите адрес публичного репозитория GitHub") from None


async def _confirmed_repository(session: AsyncSession, owner: str, name: str) -> Source | None:
    prefix = f"https://github.com/{owner.lower()}/{name.lower()}/blob/"
    rows = await session.scalars(
        select(Source)
        .where(
            Source.kind == SourceKind.DEVELOPMENT,
            Source.adapter == "github",
            Source.access == SourceAccess.PUBLIC,
            Source.status != SourceStatus.ARCHIVED,
            func.lower(Source.url.collate("C")).startswith(prefix, autoescape=True),
        )
        .limit(2)
        .with_for_update(read=True)
    )
    matches = rows.all()
    return matches[0] if len(matches) == 1 else None


async def _resolve_repository(
    owner: str, name: str, *, sessions: async_sessionmaker[AsyncSession]
) -> SourceDraft:
    try:
        async with asyncio.timeout(15):
            return await resolve_github_source(owner, name, sessions=sessions)
    except SourceUnavailable as error:
        raise HTTPException(404, str(error)) from None
    except SourceRateLimited as error:
        delay = (error.retry_at - utc_now()).total_seconds() if error.retry_at is not None else 60
        raise HTTPException(
            503,
            "Лимит запросов к GitHub исчерпан. Попробуйте позже.",
            headers={"Retry-After": str(max(1, ceil(delay)))},
        ) from None
    except TimeoutError:
        raise HTTPException(504, "GitHub не ответил вовремя") from None
    except (SourceAdapterError, ExternalRequestError, ValidationError):
        raise HTTPException(502, "Не удалось проверить репозиторий через GitHub") from None


async def _resolve_external(url: str) -> tuple[str, SourceDraft, bool]:
    try:
        address = normalize_external_address(url)
        draft, publicly_readable = await resolve_external_source(address)
        return address, draft, publicly_readable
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
    github_responses: dict[int | str, dict[str, JsonValue]] = {
        503: {
            "description": "Лимит запросов к GitHub исчерпан.",
            "headers": {
                "Retry-After": {
                    "description": "Через сколько секунд можно повторить запрос.",
                    "schema": {"type": "integer", "minimum": 1},
                }
            },
        }
    }

    @router.post(
        "",
        status_code=201,
        name="register_repository" if internal else "register",
        summary="Добавить репозиторий" if internal else "Добавить внешний источник",
        openapi_extra=address_body,
        responses=github_responses if internal else None,
    )
    async def register(request: Request, bearer: BearerCredentials) -> SourceView:
        async with editor(request, bearer, mutation=True) as (session, _):
            address = await read_json_request(
                request, SourceAddress, invalid_detail=_INVALID_REQUEST
            )
            if internal:
                owner, name = _repository_coordinates(address.url)
                existing = await _confirmed_repository(session, owner, name)
                if existing is not None:
                    return source_view(existing)
        if internal:
            draft = await _resolve_repository(owner, name, sessions=sessions)
        else:
            _, draft, publicly_readable = await _resolve_external(address.url)
        async with editor(request, bearer, mutation=True) as (session, principal):
            if internal:
                source = await register_source(
                    session, draft, principal=principal, restore_archived=True
                )
                if source.access != SourceAccess.PUBLIC:
                    source = await reconfigure_internal_source(session, source.id, draft, principal)
            else:
                source = await register_external_source(
                    session, draft, principal, publicly_readable=publicly_readable
                )
            return source_view(source)

    @router.patch(
        "/{source_id:uuid}",
        name="update_repository" if internal else "update",
        summary="Обновить адрес источника",
        description="Укажите актуальный адрес этого же источника.",
        openapi_extra=address_body,
        responses=github_responses if internal else None,
    )
    async def update(request: Request, source_id: UUID, bearer: BearerCredentials) -> SourceView:
        async with editor(request, bearer, mutation=True) as (session, _):
            source = await get_source(session, source_id, kind=kind)
            if source.status == SourceStatus.ARCHIVED:
                raise SourceNotFound("Источник не найден")
            version = source.policy_version
            address = await read_json_request(
                request, SourceAddress, invalid_detail=_INVALID_REQUEST
            )
        if internal:
            draft = await _resolve_repository(
                *_repository_coordinates(address.url), sessions=sessions
            )
        else:
            resolved_address, draft, publicly_readable = await _resolve_external(address.url)
        async with editor(request, bearer, mutation=True) as (session, principal):
            if internal:
                source = await reconfigure_internal_source(
                    session, source_id, draft, principal, expected_version=version
                )
            else:
                source = await reconfigure_external_source(
                    session,
                    source_id,
                    resolved_address,
                    draft,
                    principal,
                    expected_version=version,
                    publicly_readable=publicly_readable,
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
            data = await read_json_request(
                request, SourceEnabledUpdate, invalid_detail=_INVALID_REQUEST
            )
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
