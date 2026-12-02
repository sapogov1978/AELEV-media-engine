import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import json_request_body
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Action, AuthorizationError, Principal, authorize
from aelev_media_engine.security.api import BearerCredentials, require_api_session
from aelev_media_engine.sources.models import Source, SourceHistory
from aelev_media_engine.sources.schemas import (
    DevelopmentHistory,
    ManualImport,
    SourceAccess,
    SourceConfirmation,
    SourceDraft,
    SourceHistoryView,
    SourceImportBatch,
    SourceImportResult,
    SourceKind,
    SourceOperation,
    SourceRegistration,
    SourceRevisionView,
    SourceStatus,
    SourceUpdate,
    SourceView,
)
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
    archive_source,
    confirm_source,
    development_history,
    get_source,
    import_manual_source,
    import_source_batch,
    pause_source,
    read_source_revisions,
    register_source,
    revoke_source_access,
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
        permissions=[SourceOperation(item) for item in source.permissions],
        poll_interval_seconds=source.poll_interval_seconds,
        has_credentials=source.credential_id is not None,
        cursor=source.cursor,
        policy_version=source.policy_version,
        last_read_at=source.last_read_at,
        initial_completed_at=source.initial_completed_at,
    )


def source_router(kind: SourceKind | None) -> APIRouter:
    prefix = "/api/v1/sources"
    if kind is None:
        return APIRouter(prefix=prefix, include_in_schema=False)
    segment = "internal" if kind is SourceKind.DEVELOPMENT else "external"
    return APIRouter(prefix=f"{prefix}/{segment}", tags=[f"{segment}-sources"])


def build_source_router(
    sessions: async_sessionmaker[AsyncSession], *, kind: SourceKind | None
) -> APIRouter:
    router = source_router(kind)

    @asynccontextmanager
    async def editor(
        request: Request,
        bearer: BearerCredentials,
        *,
        source_id: UUID | None = None,
        mutation: bool = False,
    ) -> AsyncIterator[tuple[AsyncSession, Principal]]:
        try:
            async with sessions.begin() as session:
                _, principal = await require_api_session(
                    session, request, bearer, now=utc_now(), mutation=mutation
                )
                authorize(principal, Action.MANAGE_SOURCES)
                if kind is not None and source_id is not None:
                    await get_source(session, source_id, kind=kind)
                yield session, principal
        except (AuthorizationError, SourcePermissionDenied) as error:
            raise HTTPException(403, str(error)) from None
        except SourceNotFound as error:
            raise HTTPException(404, str(error)) from None
        except SourceConflict as error:
            raise HTTPException(409, str(error)) from None

    list_descriptions = {
        SourceKind.DEVELOPMENT: (
            "Репозитории AELEV для новостей разработки. "
            "Чтобы наполнить список, найдите репозитории через POST /github/discover "
            "или добавьте известный репозиторий в этом разделе."
        ),
        SourceKind.EXTERNAL: (
            "Сторонние каналы, ленты и сайты. "
            "В этом разделе можно добавить источник или импортировать ссылку вручную."
        ),
    }

    @router.get(
        "", description=list_descriptions[kind] if kind is not None else "Список источников."
    )
    async def list_sources(
        request: Request, bearer: BearerCredentials, limit: PageSize = 100, offset: PageOffset = 0
    ) -> list[SourceView]:
        async with editor(request, bearer) as (session, _):
            query = (
                select(Source).order_by(Source.created_at, Source.id).offset(offset).limit(limit)
            )
            if kind is not None:
                query = query.where(Source.kind == kind)
            sources = await session.scalars(query)
            return [source_view(source) for source in sources]

    @router.post(
        "",
        status_code=201,
        openapi_extra=json_request_body(SourceDraft if kind is None else SourceRegistration),
    )
    async def register(request: Request, bearer: BearerCredentials) -> SourceView:
        async with editor(request, bearer, mutation=True) as (session, principal):
            if kind is None:
                data = await read_source_json(request, SourceDraft)
            else:
                registration = await read_source_json(request, SourceRegistration)
                data = SourceDraft.model_validate({**registration.model_dump(), "kind": kind})
            return source_view(await register_source(session, data, principal=principal))

    async def manual_import(request: Request, bearer: BearerCredentials) -> SourceImportResult:
        async with editor(request, bearer, mutation=True) as (session, principal):
            data = await read_source_json(request, ManualImport)
            return await import_manual_source(session, data, principal)

    async def development(
        request: Request, bearer: BearerCredentials, limit: PageSize = 100, offset: PageOffset = 0
    ) -> DevelopmentHistory:
        async with editor(request, bearer) as (session, _):
            return await development_history(session, limit=limit, offset=offset)

    if kind is not SourceKind.DEVELOPMENT:
        router.add_api_route(
            "/manual-import",
            manual_import,
            methods=["POST"],
            status_code=202,
            openapi_extra=json_request_body(ManualImport),
        )
    if kind is not SourceKind.EXTERNAL:
        router.add_api_route(
            "/development" if kind is None else "/timeline", development, methods=["GET"]
        )

    @router.get("/{source_id}")
    async def show(request: Request, source_id: UUID, bearer: BearerCredentials) -> SourceView:
        async with editor(request, bearer) as (session, _):
            return source_view(await get_source(session, source_id, kind=kind))

    @router.patch("/{source_id}", openapi_extra=json_request_body(SourceUpdate))
    async def update(request: Request, source_id: UUID, bearer: BearerCredentials) -> SourceView:
        async with editor(request, bearer, source_id=source_id, mutation=True) as (
            session,
            principal,
        ):
            data = await read_source_json(request, SourceUpdate)
            return source_view(await update_source(session, source_id, data, principal))

    @router.post("/{source_id}/confirm", openapi_extra=json_request_body(SourceConfirmation))
    async def confirm(request: Request, source_id: UUID, bearer: BearerCredentials) -> SourceView:
        async with editor(request, bearer, source_id=source_id, mutation=True) as (
            session,
            principal,
        ):
            data = await read_source_json(request, SourceConfirmation)
            return source_view(await confirm_source(session, source_id, data, principal))

    @router.post("/{source_id}/pause")
    async def pause(request: Request, source_id: UUID, bearer: BearerCredentials) -> SourceView:
        async with editor(request, bearer, source_id=source_id, mutation=True) as (
            session,
            principal,
        ):
            return source_view(await pause_source(session, source_id, principal))

    @router.post("/{source_id}/revoke")
    async def revoke(request: Request, source_id: UUID, bearer: BearerCredentials) -> SourceView:
        async with editor(request, bearer, source_id=source_id, mutation=True) as (
            session,
            principal,
        ):
            return source_view(await revoke_source_access(session, source_id, principal=principal))

    @router.post("/{source_id}/archive")
    async def archive(request: Request, source_id: UUID, bearer: BearerCredentials) -> SourceView:
        async with editor(request, bearer, source_id=source_id, mutation=True) as (
            session,
            principal,
        ):
            return source_view(await archive_source(session, source_id, principal))

    async def import_batch(
        request: Request, source_id: UUID, bearer: BearerCredentials
    ) -> SourceImportResult:
        async with editor(request, bearer, source_id=source_id, mutation=True) as (session, _):
            data = await read_source_json(request, SourceImportBatch)
            if data.source_id != source_id:
                raise SourceConflict("Источник запроса не совпадает с пакетом")
            return await import_source_batch(session, data)

    if kind is not SourceKind.DEVELOPMENT:
        router.add_api_route(
            "/{source_id}/import",
            import_batch,
            methods=["POST"],
            status_code=202,
            openapi_extra=json_request_body(SourceImportBatch),
        )

    @router.get("/{source_id}/history")
    async def history(
        request: Request,
        source_id: UUID,
        bearer: BearerCredentials,
        limit: PageSize = 100,
        offset: PageOffset = 0,
    ) -> list[SourceHistoryView]:
        async with editor(request, bearer) as (session, _):
            await get_source(session, source_id, kind=kind)
            changes = await session.scalars(
                select(SourceHistory)
                .where(SourceHistory.source_id == source_id)
                .order_by(SourceHistory.version.desc())
                .offset(offset)
                .limit(limit)
            )
            return [
                SourceHistoryView(
                    version=change.version,
                    action=change.action,
                    actor_id=change.actor_id,
                    occurred_at=change.occurred_at,
                    settings=change.settings,
                )
                for change in changes
            ]

    @router.get("/{source_id}/revisions")
    async def revisions(
        request: Request,
        source_id: UUID,
        bearer: BearerCredentials,
        limit: PageSize = 100,
        offset: PageOffset = 0,
    ) -> list[SourceRevisionView]:
        async with editor(request, bearer, source_id=source_id) as (session, _):
            return await read_source_revisions(session, source_id, limit=limit, offset=offset)

    return router
