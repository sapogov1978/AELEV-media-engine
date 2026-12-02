import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from math import ceil
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import json_request_body
from aelev_media_engine.jobs import Lease, utc_now
from aelev_media_engine.security.access import Action, AuthorizationError, Principal, authorize
from aelev_media_engine.security.api import BearerCredentials, require_api_session
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalRequestError, request_external
from aelev_media_engine.source_adapters.contracts import (
    AdapterResponse,
    Fetch,
    SourceAdapterError,
    SourceBatch,
    SourceRateLimited,
    SourceUnavailable,
)
from aelev_media_engine.source_adapters.feeds import read_feed
from aelev_media_engine.source_adapters.github import API_ORIGIN, GitHubAdapter, GitHubSource
from aelev_media_engine.source_adapters.pages import read_web_page
from aelev_media_engine.sources.api import read_source_json, source_router, source_view
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.schemas import (
    InputModel,
    SourceAccess,
    SourceDraft,
    SourceImportBatch,
    SourceImportEvent,
    SourceImportResult,
    SourceKind,
    SourceOperation,
    SourceStatus,
    SourceView,
)
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
    get_source,
    import_source_batch,
    register_source,
    revoke_source_access,
)
from aelev_media_engine.worker import Handler, InvalidJobPayload, RetryJob

SOURCE_REFRESH_KIND = "sources.refresh"
GITHUB_CONTENT_TYPES = ("application/json", "application/vnd.github+json")
FEED_CONTENT_TYPES = ("application/atom+xml", "application/rss+xml", "application/xml", "text/xml")
WEB_CONTENT_TYPES = ("text/html", "application/xhtml+xml")


class DiscoveryRequest(InputModel):
    account: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")
    path: str = Field(default="CHANGELOG.md", min_length=1, max_length=1800)
    page: int = Field(default=1, ge=1, le=10_000)


class DiscoveryResponse(InputModel):
    candidates: list[SourceView]
    next_page: int | None


@dataclass(frozen=True, slots=True)
class SourceSnapshot:
    id: UUID
    adapter: str
    external_id: str
    url: str
    cursor: str | None
    policy_version: int
    may_store: bool


def _fetch_for(provider: str, account: str, origin: str, content_types: tuple[str, ...]) -> Fetch:
    scope = CredentialScope(provider, account, "read")

    async def fetch(url: str, *, headers: Mapping[str, str], max_bytes: int) -> AdapterResponse:
        response = await request_external(
            scope,
            url,
            allowed_origins=(origin,),
            allowed_content_types=content_types,
            headers=headers,
            max_body_bytes=max_bytes,
        )
        return AdapterResponse(response.status_code, response.headers, response.body, response.url)

    return fetch


def github_changelog(url: str, external_id: str) -> GitHubSource:
    parsed = urlsplit(url)
    parts = parsed.path.split("/", 5)
    if (parsed.scheme, parsed.netloc) != ("https", "github.com") or (
        not external_id.isascii()
        or not external_id.isdecimal()
        or len(parts) != 6
        or parts[3] != "blob"
        or parsed.query
        or parsed.fragment
    ):
        raise SourceAdapterError("Для GitHub нужен подтверждённый адрес файла ченджлога")
    return GitHubSource(parts[1], parts[2], unquote(parts[4]), unquote(parts[5]), int(external_id))


async def _read_public_source(source: SourceSnapshot) -> SourceBatch:
    if source.adapter == "github":
        changelog = github_changelog(source.url, source.external_id)
        adapter = GitHubAdapter(
            _fetch_for("github", str(source.id), API_ORIGIN, GITHUB_CONTENT_TYPES)
        )
        return await adapter.read_changelog(
            changelog, cursor=source.cursor, include_content=source.may_store
        )
    url = urlsplit(source.url)
    origin = f"{url.scheme}://{url.netloc}"
    if source.adapter == "rss":
        return await read_feed(
            _fetch_for("rss", str(source.id), origin, FEED_CONTENT_TYPES),
            source.url,
            cursor=source.cursor,
            include_content=source.may_store,
        )
    if source.adapter == "web":
        return await read_web_page(
            _fetch_for("web", str(source.id), origin, WEB_CONTENT_TYPES),
            source.url,
            cursor=source.cursor,
            include_content=source.may_store,
        )
    raise SourceAdapterError("Для источника используется другой способ получения событий")


async def _editor(session: AsyncSession, request: Request, bearer: BearerCredentials) -> Principal:
    _, actor = await require_api_session(session, request, bearer, now=utc_now(), mutation=True)
    try:
        authorize(actor, Action.MANAGE_SOURCES)
    except AuthorizationError:
        raise HTTPException(403, "Недостаточно полномочий") from None
    return actor


def _snapshot(source: Source) -> SourceSnapshot:
    if source.status != SourceStatus.ACTIVE or source.access != SourceAccess.PUBLIC:
        raise SourcePermissionDenied("Нужен активный источник с подтверждённым публичным доступом")
    return SourceSnapshot(
        source.id,
        source.adapter,
        source.external_id,
        source.url,
        source.cursor,
        source.policy_version,
        SourceOperation.STORE in source.permissions,
    )


async def _match_source(session: AsyncSession, snapshot: SourceSnapshot) -> None:
    current = _snapshot(await get_source(session, snapshot.id, lock=True))
    if current != snapshot:
        raise SourceConflict("Источник или курсор изменился во время синхронизации")


async def _import_read(
    session: AsyncSession, snapshot: SourceSnapshot, batch: SourceBatch
) -> SourceImportResult:
    records = tuple(SourceImportEvent.model_validate(record.as_event()) for record in batch.records)
    results = []
    for offset in range(0, max(len(records), 1), 100):
        advance = (batch.advance_cursor or not records) and offset + 100 >= len(records)
        result = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=snapshot.id,
                records=records[offset : offset + 100],
                expected_cursor=snapshot.cursor if advance else None,
                next_cursor=batch.next_cursor
                if batch.advance_cursor and advance
                else (snapshot.cursor if advance else None),
                advance_cursor=advance,
                initial_complete=batch.initial_complete and advance,
                expected_version=snapshot.policy_version,
            ),
        )
        results.extend(result.records)
    return result.model_copy(update={"records": results})


async def _skip_refresh(_session: AsyncSession, _lease: Lease) -> None:
    """Завершить задачу для утратившего допуск источника."""


async def prepare_source_refresh(
    sessions: async_sessionmaker[AsyncSession], lease: Lease
) -> Handler:
    raw_id = lease.payload.get("source_id")
    version = lease.payload.get("policy_version")
    if not isinstance(raw_id, str) or type(version) is not int or version < 1:
        raise InvalidJobPayload("Требуются идентификатор источника и версия правил")
    try:
        source_id = UUID(raw_id)
    except ValueError:
        raise InvalidJobPayload("Некорректный идентификатор источника") from None
    try:
        async with sessions() as session:
            snapshot = _snapshot(await get_source(session, source_id))
    except (SourceNotFound, SourcePermissionDenied):
        return _skip_refresh
    if snapshot.policy_version != version:
        return _skip_refresh

    try:
        async with asyncio.timeout(20):
            batch = await _read_public_source(snapshot)
    except SourceUnavailable:
        batch = None
    except SourceRateLimited as error:
        if error.retry_at is not None:
            raise RetryJob(error.retry_at) from None
        raise

    async def apply(session: AsyncSession, _lease: Lease) -> None:
        try:
            current = _snapshot(await get_source(session, source_id, lock=True))
        except (SourceNotFound, SourcePermissionDenied):
            return
        if current.policy_version != snapshot.policy_version:
            return
        if current != snapshot:
            raise SourceConflict("Курсор источника изменился во время фонового чтения")
        if batch is None:
            await revoke_source_access(session, source_id)
        else:
            await _import_read(session, snapshot, batch)

    return apply


def _rate_limited(error: SourceRateLimited) -> HTTPException:
    headers = None
    if error.retry_at is not None:
        wait = max(1, ceil((error.retry_at - utc_now()).total_seconds()))
        headers = {"Retry-After": str(wait)}
    return HTTPException(429, "Провайдер временно ограничил чтение", headers=headers)


def build_source_sync_router(
    sessions: async_sessionmaker[AsyncSession], *, kind: SourceKind | None
) -> APIRouter:
    router = source_router(kind)

    async def discover_github(request: Request, bearer: BearerCredentials) -> DiscoveryResponse:
        async with sessions() as session:
            await _editor(session, request, bearer)
        command = await read_source_json(request, DiscoveryRequest)
        adapter = GitHubAdapter(
            _fetch_for("github", command.account, API_ORIGIN, GITHUB_CONTENT_TYPES)
        )
        try:
            page = await adapter.discover(command.account, page=command.page)
            drafts = []
            for candidate in page.candidates:
                config = GitHubSource(
                    candidate.owner,
                    candidate.repository,
                    candidate.default_branch,
                    command.path,
                    candidate.repository_id,
                )
                url = (
                    f"https://github.com/{config.owner}/{config.repository}/blob/"
                    f"{quote(config.branch, safe='')}/{quote(config.path, safe='/')}"
                )
                drafts.append(
                    SourceDraft(
                        adapter="github",
                        external_id=str(config.repository_id),
                        display_name=f"{config.owner}/{config.repository}",
                        url=url,
                        kind=SourceKind.DEVELOPMENT,
                    )
                )
        except SourceRateLimited as error:
            raise _rate_limited(error) from None
        except (SourceAdapterError, ExternalRequestError, ValidationError):
            raise HTTPException(502, "GitHub не вернул список доступных репозиториев") from None
        try:
            async with sessions.begin() as session:
                actor = await _editor(session, request, bearer)
                candidates = []
                for draft in drafts:
                    entry = await register_source(session, draft, principal=actor)
                    candidates.append(source_view(entry))
        except SourceConflict:
            raise HTTPException(409, "Найденное подключение уже используется") from None
        return DiscoveryResponse(candidates=candidates, next_page=page.next_page)

    if kind is not SourceKind.EXTERNAL:
        router.add_api_route(
            "/github/discover",
            discover_github,
            methods=["POST"],
            summary="Найти репозитории AELEV в аккаунте GitHub",
            description=(
                "Укажите имя аккаунта в поле account. Найденные публичные репозитории "
                "появятся в списке внутренних источников со статусом candidate."
            ),
            openapi_extra=json_request_body(DiscoveryRequest),
        )

    @router.post("/{source_id}/sync")
    async def sync_source(
        source_id: UUID, request: Request, bearer: BearerCredentials
    ) -> SourceImportResult:
        try:
            async with sessions() as session:
                await _editor(session, request, bearer)
                snapshot = _snapshot(await get_source(session, source_id, kind=kind))
            try:
                async with asyncio.timeout(20):
                    batch = await _read_public_source(snapshot)
            except SourceUnavailable:
                async with sessions.begin() as session:
                    await _editor(session, request, bearer)
                    await _match_source(session, snapshot)
                    await revoke_source_access(session, source_id)
                raise HTTPException(
                    409, "Источник приостановлен до подтверждения доступа"
                ) from None
            async with sessions.begin() as session:
                await _editor(session, request, bearer)
                await _match_source(session, snapshot)
                return await _import_read(session, snapshot, batch)
        except SourceNotFound:
            raise HTTPException(404, "Источник не найден") from None
        except SourcePermissionDenied:
            raise HTTPException(403, "Синхронизация источника не разрешена") from None
        except SourceConflict:
            raise HTTPException(409, "Источник, ревизия или курсор изменились") from None
        except SourceRateLimited as error:
            raise _rate_limited(error) from None
        except TimeoutError:
            raise HTTPException(504, "Источник не ответил в пределах времени обработки") from None
        except (SourceAdapterError, ExternalRequestError, ValidationError):
            raise HTTPException(502, "Ответ источника не прошёл проверку") from None

    return router
