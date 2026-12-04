import asyncio
from collections.abc import Awaitable, Callable, Mapping
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.jobs import Lease, utc_now
from aelev_media_engine.security.access import Principal
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import request_external
from aelev_media_engine.source_adapters.contracts import (
    AdapterResponse,
    Fetch,
    SourceAdapterError,
    SourceBatch,
    SourceRateLimited,
    SourceUnavailable,
    https_url,
    revision_digest,
)
from aelev_media_engine.source_adapters.runtime import (
    RepositoryLocation,
    SourceAdapter,
    SourceSnapshot,
    SourceTransport,
    source_adapters,
)
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.schemas import (
    SourceAccess,
    SourceDraft,
    SourceImportBatch,
    SourceImportEvent,
    SourceOperation,
    SourceStatus,
)
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
    get_source,
    import_source_batch,
    revoke_source_access,
)
from aelev_media_engine.worker import Handler, InvalidJobPayload, RetryJob

SOURCE_REFRESH_KIND = "sources.refresh"


def normalize_external_address(value: str) -> str:
    url = https_url(value if "://" in value else f"https://{value}")
    parsed = urlsplit(url)
    if "\\" in url or any(character.isspace() for character in url):
        raise SourceAdapterError("Некорректный адрес источника")
    return urlunsplit(("https", parsed.netloc.lower(), parsed.path or "/", parsed.query, ""))


def _find_address(
    address: str, adapters: dict[str, SourceAdapter]
) -> tuple[SourceAdapter, SourceDraft] | None:
    for adapter in adapters.values():
        if (
            adapter.find_address is not None
            and (draft := adapter.find_address(address)) is not None
        ):
            return adapter, draft
    return None


def canonical_external_source_address(value: str) -> str:
    address = normalize_external_address(value)
    found = _find_address(address, source_adapters())
    return address if found is None else found[1].url


def repository_location(value: str) -> RepositoryLocation:
    for adapter in source_adapters().values():
        if adapter.find_repository is None:
            continue
        try:
            owner, name, url = adapter.find_repository(value)
        except SourceAdapterError:
            continue
        return RepositoryLocation(adapter.key, owner, name, url)
    raise SourceAdapterError("Введите адрес публичного репозитория")


def internal_repository_address(value: str) -> tuple[str, str, str]:
    location = repository_location(value)
    return location.owner, location.name, location.url


async def resolve_external_source(address: str) -> tuple[SourceDraft, bool]:
    adapters = source_adapters()
    found = _find_address(address, adapters)
    if found is not None:
        adapter, draft = found
        checked = (
            await adapter.probe_address(draft, _transport()) if adapter.probe_address else False
        )
        return draft, checked

    probes = {
        content_type: (adapter.key, adapter.probe_content)
        for adapter in adapters.values()
        if adapter.probe_content is not None
        for content_type in adapter.content_types
    }
    if not probes:
        raise SourceAdapterError("Чтение страниц и лент недоступно")
    response = await request_external(
        CredentialScope("web", "source-registration", "read"),
        address,
        allowed_content_types=tuple(probes),
    )
    if response.status_code == 429:
        raise SourceRateLimited()
    if response.status_code in {401, 403, 404, 410, 451}:
        raise SourceUnavailable("Страница или лента недоступна публично")
    if response.status_code != 200 or response.content_type not in probes:
        raise SourceAdapterError("По адресу должна быть доступна веб-страница или лента RSS/Atom")
    resolved = normalize_external_address(response.url)

    async def fetched(url: str, *, headers: Mapping[str, str], max_bytes: int) -> AdapterResponse:
        return AdapterResponse(response.status_code, response.headers, response.body, resolved)

    key, probe = probes[response.content_type]
    await probe(fetched, resolved)
    return (
        SourceDraft(
            adapter=key,
            external_id="sha256:" + revision_digest(resolved),
            display_name=urlsplit(resolved).netloc,
            url=resolved,
        ),
        True,
    )


def _fetch_for(
    provider: str,
    account: str,
    origin: str,
    content_types: tuple[str, ...],
    *,
    before_request: Callable[[], Awaitable[None]] | None = None,
    adapter_headers: tuple[str, ...] = (),
) -> Fetch:
    scope = CredentialScope(provider, account, "read")

    async def fetch(url: str, *, headers: Mapping[str, str], max_bytes: int) -> AdapterResponse:
        response = await request_external(
            scope,
            url,
            allowed_origins=(origin,),
            allowed_content_types=content_types,
            headers=headers,
            max_body_bytes=max_bytes,
            before_request=before_request,
            adapter_headers=adapter_headers,
        )
        return AdapterResponse(response.status_code, response.headers, response.body, response.url)

    return fetch


def _transport() -> SourceTransport:
    return SourceTransport(_fetch_for, utc_now)


async def _read_public_source(
    source: SourceSnapshot, *, sessions: async_sessionmaker[AsyncSession]
) -> SourceBatch:
    adapter = source_adapters().get(source.adapter)
    if adapter is None:
        raise SourceAdapterError("Адаптер источника недоступен")
    return await adapter.read(source, sessions, _transport())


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


async def _import_read(session: AsyncSession, snapshot: SourceSnapshot, batch: SourceBatch) -> None:
    records = tuple(SourceImportEvent.model_validate(record.as_event()) for record in batch.records)
    for offset in range(0, max(len(records), 1), 100):
        advance = (batch.advance_cursor or not records) and offset + 100 >= len(records)
        await import_source_batch(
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
            batch = await _read_public_source(snapshot, sessions=sessions)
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


async def discover_repositories(
    sessions: async_sessionmaker[AsyncSession],
    account: str,
    *,
    adapter: str,
    path: str = "CHANGELOG.md",
    page: int = 1,
    principal: Principal | None = None,
) -> tuple[list[Source], int | None]:
    registered = source_adapters().get(adapter)
    if registered is None or registered.discover_repositories is None:
        raise SourceAdapterError("Адаптер не поддерживает поиск репозиториев")
    return await registered.discover_repositories(
        sessions, account, transport=_transport(), path=path, page=page, principal=principal
    )


async def resolve_repository(
    location: RepositoryLocation, *, sessions: async_sessionmaker[AsyncSession]
) -> SourceDraft:
    registered = source_adapters().get(location.adapter)
    if registered is None or registered.resolve_repository is None:
        raise SourceAdapterError("Адаптер не поддерживает проверку репозитория")
    return await registered.resolve_repository(
        location.owner, location.name, sessions=sessions, transport=_transport()
    )
