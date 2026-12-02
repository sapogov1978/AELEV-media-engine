import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import json_request_body
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Action, AuthorizationError, Principal, authorize
from aelev_media_engine.security.api import BearerCredentials, require_api_session
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.schemas import (
    SourceAccess,
    SourceDraft,
    SourceEnabledUpdate,
    SourceKind,
    SourceOperation,
    SourceRegistration,
    SourceStatus,
    SourceUpdate,
    SourceView,
)
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
    archive_source,
    get_source,
    register_source,
    set_source_enabled,
    update_source,
)

type PageSize = Annotated[int, Query(ge=1, le=100)]
type PageOffset = Annotated[int, Query(ge=0, le=2_147_483_647)]
_MAX_BODY_BYTES = 512 * 1024
_BODY_TIMEOUT = 10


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
    return SourceView(
        id=source.id,
        adapter=source.adapter,
        external_id=source.external_id,
        display_name=source.display_name,
        url=source.url,
        kind=SourceKind(source.kind),
        access=SourceAccess(source.access),
        status=SourceStatus(source.status),
        enabled=source.status == SourceStatus.ACTIVE,
        permissions=[SourceOperation(item) for item in source.permissions],
        poll_interval_seconds=source.poll_interval_seconds,
        has_credentials=source.credential_id is not None,
        cursor=source.cursor,
        policy_version=source.policy_version,
        last_read_at=source.last_read_at,
        initial_completed_at=source.initial_completed_at,
    )


def build_source_router(
    sessions: async_sessionmaker[AsyncSession], *, kind: SourceKind
) -> APIRouter:
    section = "internal" if kind is SourceKind.DEVELOPMENT else "external"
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

    @router.post(
        "",
        status_code=201,
        summary="Создать источник",
        openapi_extra=json_request_body(SourceRegistration),
    )
    async def register(request: Request, bearer: BearerCredentials) -> SourceView:
        async with editor(request, bearer, mutation=True) as (session, principal):
            registration = await read_source_json(request, SourceRegistration)
            draft = SourceDraft(**registration.model_dump(), kind=kind)
            return source_view(
                await register_source(session, draft, principal=principal, restore_archived=True)
            )

    @router.get("/{source_id:uuid}", summary="Получить источник")
    async def show(request: Request, source_id: UUID, bearer: BearerCredentials) -> SourceView:
        async with editor(request, bearer) as (session, _):
            source = await get_source(session, source_id, kind=kind)
            if source.status == SourceStatus.ARCHIVED:
                raise SourceNotFound("Источник не найден")
            return source_view(source)

    @router.patch(
        "/{source_id:uuid}",
        summary="Изменить источник",
        description="Укажите access для подтверждения или отзыва доступа.",
        openapi_extra=json_request_body(
            SourceUpdate,
            examples={
                "settings": {"summary": "Изменить название", "value": {"display_name": "Источник"}},
                "activate": {
                    "summary": "Подтвердить публичный доступ",
                    "value": {"access": "public"},
                },
                "revoke": {"summary": "Отозвать доступ", "value": {"access": "revoked"}},
            },
        ),
    )
    async def update(request: Request, source_id: UUID, bearer: BearerCredentials) -> SourceView:
        async with editor(request, bearer, mutation=True) as (session, principal):
            data = await read_source_json(request, SourceUpdate)
            return source_view(await update_source(session, source_id, data, principal, kind=kind))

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
