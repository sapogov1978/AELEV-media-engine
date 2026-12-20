import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from math import ceil
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import JsonValue, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import (
    PAGE_RESPONSES,
    RequestedTotal,
    json_request_body,
    read_json_request,
)
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Action, AuthorizationError, Principal, authorize
from aelev_media_engine.security.api import BearerCredentials, require_api_session
from aelev_media_engine.security.egress import ExternalRequestError
from aelev_media_engine.source_adapters.contracts import (
    FeedFormatError,
    SourceAdapterError,
    SourcePreview,
    SourceRateLimited,
    SourceUnavailable,
)
from aelev_media_engine.source_adapters.runtime import RepositoryLocation, source_adapters
from aelev_media_engine.source_sync import (
    ExternalSourceResolution,
    normalize_external_address,
    repository_location,
    resolve_external_source,
    resolve_repository,
)
from aelev_media_engine.sources.diagnostics import diagnose
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.removal import RemovalPreview, archive_source, removal_preview
from aelev_media_engine.sources.schemas import (
    ExternalSourcePreview,
    SourceAccess,
    SourceAddress,
    SourceDiagnostics,
    SourceDraft,
    SourceEnabledUpdate,
    SourceKind,
    SourceOperation,
    SourcePolicyInput,
    SourcePollingInput,
    SourceStatus,
    SourceUpdate,
    SourceView,
)
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
    find_confirmed_repository,
    get_registered_source,
    get_source,
    list_registered_sources,
    reconfigure_external_source,
    reconfigure_internal_source,
    register_external_source,
    register_source,
    set_source_enabled,
    update_source,
)

type PageSize = Annotated[int, Query(ge=1, le=100)]
type PageOffset = Annotated[int, Query(ge=0, le=2_147_483_647)]
_INVALID_REQUEST = "Некорректный запрос к источнику"
_REPOSITORY_EXAMPLE = "https://github.com/example-org/example-project"


def source_view(source: Source) -> SourceView:
    url = source.url
    if source.kind == SourceKind.DEVELOPMENT:
        adapter = source_adapters().get(source.adapter)
        if adapter is not None and adapter.repository_url is not None:
            url = adapter.repository_url(url)
    return SourceView(
        id=source.id,
        url=url,
        display_name=source.display_name,
        enabled=source.status == SourceStatus.ACTIVE,
    )


def _repository_coordinates(address: str) -> RepositoryLocation:
    try:
        return repository_location(address)
    except SourceAdapterError:
        raise HTTPException(422, "Введите адрес публичного репозитория") from None


async def _resolve_repository(
    repository: RepositoryLocation, *, sessions: async_sessionmaker[AsyncSession]
) -> SourceDraft:
    try:
        async with asyncio.timeout(15):
            return await resolve_repository(repository, sessions=sessions)
    except SourceUnavailable as error:
        raise HTTPException(404, str(error)) from None
    except SourceRateLimited as error:
        delay = (error.retry_at - utc_now()).total_seconds() if error.retry_at is not None else 60
        raise HTTPException(
            503,
            "GitHub временно ограничил запросы. Попробуйте позже.",
            headers={"Retry-After": str(max(1, ceil(delay)))},
        ) from None
    except TimeoutError:
        raise HTTPException(504, "Источник не ответил вовремя") from None
    except (SourceAdapterError, ExternalRequestError, ValidationError):
        raise HTTPException(502, "Не удалось проверить репозиторий") from None


async def _resolve_external(url: str) -> tuple[str, ExternalSourceResolution]:
    try:
        address = normalize_external_address(url)
        return address, await resolve_external_source(address)
    except SourceUnavailable as error:
        raise HTTPException(404, str(error)) from None
    except SourceRateLimited:
        raise HTTPException(503, "Источник ограничил запросы. Попробуйте позже.") from None
    except FeedFormatError as error:
        raise HTTPException(422, str(error)) from None
    except SourceAdapterError:
        raise HTTPException(422, "Укажите адрес доступной страницы, ленты или канала") from None
    except ExternalRequestError as error:
        if error.code in {"invalid_url", "blocked_address", "unsupported_response"}:
            raise HTTPException(422, "Укажите публичный HTTPS-адрес страницы или ленты") from None
        raise HTTPException(502, "Не удалось проверить внешний источник") from None
    except ValidationError:
        raise HTTPException(422, "Некорректные данные источника") from None


@dataclass(frozen=True, slots=True)
class DiscoveredSource:
    kind: SourceKind
    draft: SourceDraft
    address: str
    publicly_readable: bool
    preview: SourcePreview | None = None


async def confirmed_source_at(
    session: AsyncSession, kind: SourceKind, address: str
) -> Source | None:
    if kind is not SourceKind.DEVELOPMENT:
        return None
    repository = _repository_coordinates(address)
    return await find_confirmed_repository(session, repository.owner, repository.name)


async def discover_source(
    sessions: async_sessionmaker[AsyncSession], kind: SourceKind, address: str
) -> DiscoveredSource:
    if kind is SourceKind.DEVELOPMENT:
        draft = await _resolve_repository(_repository_coordinates(address), sessions=sessions)
        return DiscoveredSource(kind, draft, draft.url, True)
    normalized, result = await _resolve_external(address)
    return DiscoveredSource(
        kind, result.draft, normalized, result.publicly_readable, result.preview
    )


async def register_discovered_source(
    session: AsyncSession,
    source: DiscoveredSource,
    principal: Principal,
) -> Source:
    if source.kind is SourceKind.DEVELOPMENT:
        saved = await register_source(
            session, source.draft, principal=principal, restore_archived=True
        )
        if saved.access != SourceAccess.PUBLIC:
            return await reconfigure_internal_source(session, saved.id, source.draft, principal)
        return saved
    return await register_external_source(
        session,
        source.draft,
        principal,
        publicly_readable=source.publicly_readable,
        verified_title=source.preview.title if source.preview is not None else None,
    )


async def update_discovered_source(
    session: AsyncSession,
    source_id: UUID,
    source: DiscoveredSource,
    principal: Principal,
    *,
    expected_version: int,
) -> Source:
    if source.kind is SourceKind.DEVELOPMENT:
        return await reconfigure_internal_source(
            session, source_id, source.draft, principal, expected_version=expected_version
        )
    return await reconfigure_external_source(
        session,
        source_id,
        source.address,
        source.draft,
        principal,
        expected_version=expected_version,
        publicly_readable=source.publicly_readable,
        verified_title=source.preview.title if source.preview is not None else None,
    )


def needs_public_recheck(source: Source) -> bool:
    """Повторить проверку только для кандидата, который допускает публичный предпросмотр."""
    if (
        source.kind != SourceKind.EXTERNAL
        or source.status != SourceStatus.CANDIDATE
        or source.access != SourceAccess.UNVERIFIED
    ):
        return False
    adapter = source_adapters().get(source.adapter)
    return bool(adapter and adapter.accepts_public_probe and adapter.accepts_public_probe(source))


async def check_before_enabling(source: Source) -> ExternalSourceResolution:
    _, result = await _resolve_external(source.url)
    if not result.publicly_readable:
        raise SourceConflict(
            "Публичный предпросмотр канала недоступен. Повторите включение позже "
            "или дождитесь сообщения от подключённого бота."
        )
    if (
        result.draft.adapter != source.adapter
        or result.draft.external_id != source.external_id
        or result.draft.url != source.url
    ):
        raise SourceConflict("Адрес или имя канала изменились. Проверьте адрес источника.")
    return result


async def enable_checked_source(
    session: AsyncSession,
    source_id: UUID,
    principal: Principal,
    checked: ExternalSourceResolution,
    *,
    expected_version: int,
) -> Source:
    source = await reconfigure_external_source(
        session,
        source_id,
        checked.draft.url,
        checked.draft,
        principal,
        expected_version=expected_version,
        publicly_readable=checked.publicly_readable,
        verified_title=checked.preview.title if checked.preview else None,
    )
    return await set_source_enabled(
        session,
        source_id,
        True,
        principal,
        kind=SourceKind.EXTERNAL,
        expected_version=source.policy_version,
    )


def build_source_router(
    sessions: async_sessionmaker[AsyncSession], *, kind: SourceKind
) -> APIRouter:
    internal = kind is SourceKind.DEVELOPMENT
    section = "internal" if internal else "external"
    router = APIRouter(prefix=f"/api/v1/sources/{section}", tags=[f"{section}-sources"])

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
                    authorize(principal, Action.MANAGE_SOURCES)
                yield session, principal
        except (AuthorizationError, SourcePermissionDenied) as error:
            raise HTTPException(403, str(error)) from None
        except SourceNotFound as error:
            raise HTTPException(404, str(error)) from None
        except SourceConflict as error:
            raise HTTPException(409, str(error)) from None

    @router.get("", summary="Список источников", responses=PAGE_RESPONSES)
    async def list_sources(
        request: Request,
        bearer: BearerCredentials,
        report_total: RequestedTotal,
        limit: PageSize = 100,
        offset: PageOffset = 0,
    ) -> list[SourceView]:
        async with actor(request, bearer) as (session, _):
            sources = await list_registered_sources(
                session, kind, limit=limit, offset=offset, report_total=report_total
            )
            return [source_view(source) for source in sources]

    @router.get("/{source_id:uuid}", summary="Получить источник")
    async def show(request: Request, source_id: UUID, bearer: BearerCredentials) -> SourceView:
        async with actor(request, bearer) as (session, _):
            source = await get_registered_source(session, source_id, kind)
            return source_view(source)

    @router.get("/{source_id:uuid}/diagnostics", summary="Проверить состояние источника")
    async def diagnostics(
        request: Request, source_id: UUID, bearer: BearerCredentials
    ) -> SourceDiagnostics:
        async with actor(request, bearer) as (session, principal):
            authorize(principal, Action.MANAGE_SOURCES)
            return await diagnose(session, await get_registered_source(session, source_id, kind))

    settings_input = SourcePolicyInput if internal else SourcePollingInput

    @router.put(
        "/{source_id:uuid}/permissions" if internal else "/{source_id:uuid}/polling",
        summary="Изменить разрешения и интервал опроса" if internal else "Изменить интервал опроса",
        openapi_extra=json_request_body(settings_input),
    )
    async def change_settings(
        request: Request, source_id: UUID, bearer: BearerCredentials
    ) -> SourceDiagnostics:
        async with actor(request, bearer, mutation=True) as (session, principal):
            data = await read_json_request(
                request, settings_input, invalid_detail="Проверьте настройки источника"
            )
            previous = await get_source(session, source_id, kind=kind, lock=True)
            if previous.status == SourceStatus.ARCHIVED:
                raise SourceNotFound("Источник не найден")
            if previous.policy_version != data.expected_version:
                raise SourceConflict("Настройки изменились. Откройте карточку источника заново.")
            update = SourceUpdate(poll_interval_seconds=data.poll_interval_seconds)
            if isinstance(data, SourcePolicyInput):
                if data.model and not data.store:
                    raise HTTPException(422, "Для передачи модели разрешите хранение текста")
                allowed = frozenset(
                    op
                    for op, enabled in (
                        (SourceOperation.VIEW, data.view),
                        (SourceOperation.STORE, data.store),
                        (SourceOperation.MODEL, data.model),
                        (SourceOperation.REUSE, SourceOperation.REUSE in previous.permissions),
                    )
                    if enabled
                )
                update = update.model_copy(update={"permissions": allowed})
            source = await update_source(session, source_id, update, principal, kind=kind)
            await session.flush()
            return await diagnose(session, source)

    examples: dict[str, JsonValue] = (
        {"repository": {"summary": "Репозиторий разработки", "value": {"url": _REPOSITORY_EXAMPLE}}}
        if internal
        else {
            "telegram": {"summary": "Публичный канал Telegram", "value": {"url": "@mql5ru"}},
            "page": {"summary": "Веб-страница", "value": {"url": "https://www.w3.org/blog/"}},
            "feed": {"summary": "Лента RSS", "value": {"url": "https://www.w3.org/blog/feed/"}},
        }
    )
    address_body = json_request_body(SourceAddress, examples=examples)
    if not internal:

        @router.post(
            "/preview",
            summary="Проверить адрес внешнего источника",
            openapi_extra=address_body,
        )
        async def preview_source(
            request: Request, bearer: BearerCredentials
        ) -> ExternalSourcePreview:
            async with actor(request, bearer, mutation=True):
                data = await read_json_request(
                    request, SourceAddress, invalid_detail=_INVALID_REQUEST
                )
            _, result = await _resolve_external(data.url)
            preview = result.preview or SourcePreview()
            return ExternalSourcePreview(
                url=result.draft.url,
                display_name=result.draft.display_name,
                publicly_readable=result.publicly_readable,
                description=preview.description,
                latest_post_url=preview.latest_post_url,
                latest_post_at=preview.latest_post_at,
            )

    rate_limit_responses: dict[int | str, dict[str, JsonValue]] = {
        503: {
            "description": "GitHub временно ограничил запросы.",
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
        responses=rate_limit_responses if internal else None,
    )
    async def register(request: Request, bearer: BearerCredentials) -> SourceView:
        async with actor(request, bearer, mutation=True) as (session, _):
            address = await read_json_request(
                request, SourceAddress, invalid_detail=_INVALID_REQUEST
            )
            existing = await confirmed_source_at(session, kind, address.url)
            if existing is not None:
                return source_view(existing)
        discovered = await discover_source(sessions, kind, address.url)
        async with actor(request, bearer, mutation=True) as (session, principal):
            source = await register_discovered_source(session, discovered, principal)
            return source_view(source)

    @router.patch(
        "/{source_id:uuid}",
        name="update_repository" if internal else "update",
        summary="Обновить адрес источника",
        description="Укажите актуальный адрес этого же источника.",
        openapi_extra=address_body,
        responses=rate_limit_responses if internal else None,
    )
    async def update(request: Request, source_id: UUID, bearer: BearerCredentials) -> SourceView:
        async with actor(request, bearer, mutation=True) as (session, _):
            source = await get_registered_source(session, source_id, kind)
            version = source.policy_version
            address = await read_json_request(
                request, SourceAddress, invalid_detail=_INVALID_REQUEST
            )
        discovered = await discover_source(sessions, kind, address.url)
        async with actor(request, bearer, mutation=True) as (session, principal):
            source = await update_discovered_source(
                session, source_id, discovered, principal, expected_version=version
            )
            return source_view(source)

    @router.put(
        "/{source_id:uuid}/enabled",
        summary="Включить или выключить источник",
        description=(
            "Включение требует подтверждённого доступа."
            if internal
            else "Для канала Telegram без подтверждения приложение повторяет проверку по имени."
        ),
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
        async with actor(request, bearer, mutation=True) as (session, principal):
            data = await read_json_request(
                request, SourceEnabledUpdate, invalid_detail=_INVALID_REQUEST
            )
            pending = (
                await get_registered_source(session, source_id, kind)
                if data.enabled and not internal
                else None
            )
            if pending is None or not needs_public_recheck(pending):
                return source_view(
                    await set_source_enabled(session, source_id, data.enabled, principal, kind=kind)
                )
            version = pending.policy_version

        # Не удерживаем транзакцию во время запроса к провайдеру.
        try:
            checked = await check_before_enabling(pending)
        except SourceConflict as error:
            raise HTTPException(409, str(error)) from None
        async with actor(request, bearer, mutation=True) as (session, principal):
            return source_view(
                await enable_checked_source(
                    session, source_id, principal, checked, expected_version=version
                )
            )

    @router.get(
        "/{source_id:uuid}/removal", summary="Проверить материалы перед удалением источника"
    )
    async def preview_removal(
        request: Request, source_id: UUID, response: Response, bearer: BearerCredentials
    ) -> RemovalPreview:
        async with actor(request, bearer) as (session, principal):
            authorize(principal, Action.MANAGE_SOURCES)
            response.headers["Cache-Control"] = "no-store"
            source = await get_registered_source(session, source_id, kind)
            return await removal_preview(session, source)

    @router.delete(
        "/{source_id:uuid}",
        status_code=204,
        summary="Удалить источник и его неопубликованные материалы",
        responses={409: {"description": "Обновите подтверждение или проверьте начатую отправку."}},
    )
    async def remove(
        request: Request,
        source_id: UUID,
        bearer: BearerCredentials,
        confirmation: Annotated[
            str | None,
            Query(
                max_length=64,
                description="Значение confirmation из GET /{source_id}/removal",
            ),
        ] = None,
    ) -> Response:
        async with actor(request, bearer, mutation=True) as (session, principal):
            await archive_source(
                session, source_id, principal, kind=kind, confirmation=confirmation
            )
        return Response(status_code=204)

    return router
