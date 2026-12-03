import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.github_budget import GitHubRequestBudget
from aelev_media_engine.jobs import Lease, utc_now
from aelev_media_engine.security.access import Action, Principal, authorize
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalRequestError, request_external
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
from aelev_media_engine.source_adapters.feeds import FEED_CONTENT_TYPES, read_feed
from aelev_media_engine.source_adapters.github import (
    API_ORIGIN,
    GitHubAdapter,
    GitHubCandidate,
    GitHubSource,
    github_rate_limited,
    github_reset_at,
    github_retry_at,
)
from aelev_media_engine.source_adapters.pages import read_web_page
from aelev_media_engine.source_adapters.telegram import telegram_channel_address
from aelev_media_engine.source_adapters.telegram_preview import (
    TELEGRAM_PREVIEW_ORIGIN,
    read_telegram_preview,
)
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.schemas import (
    SourceAccess,
    SourceDraft,
    SourceImportBatch,
    SourceImportEvent,
    SourceKind,
    SourceOperation,
    SourceStatus,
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
DEFAULT_CHANGELOG = "CHANGELOG.md"
WEB_CONTENT_TYPES = ("text/html", "application/xhtml+xml")
_PUBLIC_SOURCE_TYPES = (*FEED_CONTENT_TYPES, *WEB_CONTENT_TYPES)
_GITHUB_RATE_LIMIT_FALLBACK = timedelta(minutes=1)


def normalize_external_address(value: str) -> str:
    url = https_url(value if "://" in value else f"https://{value}")
    parsed = urlsplit(url)
    if "\\" in url or any(character.isspace() for character in url):
        raise SourceAdapterError("Некорректный адрес источника")
    return urlunsplit(("https", parsed.netloc.lower(), parsed.path or "/", parsed.query, ""))


async def resolve_external_source(address: str) -> tuple[SourceDraft, bool]:
    username = telegram_channel_address(address)
    if username is not None:
        draft = SourceDraft(
            adapter="telegram",
            external_id=f"@{username}",
            display_name=f"@{username}",
            url=f"https://t.me/{username}",
        )
        try:
            await _read_public_telegram(username, cursor=None)
        except (ExternalRequestError, SourceAdapterError):
            return draft, False
        return draft, True

    response = await request_external(
        CredentialScope("web", "source-registration", "read"),
        address,
        allowed_content_types=_PUBLIC_SOURCE_TYPES,
    )
    if response.status_code == 429:
        raise SourceRateLimited()
    if response.status_code in {401, 403, 404, 410, 451}:
        raise SourceUnavailable("Страница или лента недоступна публично")
    if response.status_code != 200 or response.content_type not in _PUBLIC_SOURCE_TYPES:
        raise SourceAdapterError("По адресу должна быть доступна веб-страница или лента RSS/Atom")
    resolved = normalize_external_address(response.url)

    async def fetched(url: str, *, headers: Mapping[str, str], max_bytes: int) -> AdapterResponse:
        return AdapterResponse(response.status_code, response.headers, response.body, resolved)

    if response.content_type in FEED_CONTENT_TYPES:
        await read_feed(fetched, resolved)
        adapter = "rss"
    else:
        await read_web_page(fetched, resolved)
        adapter = "web"
    return (
        SourceDraft(
            adapter=adapter,
            external_id="sha256:" + revision_digest(resolved),
            display_name=urlsplit(resolved).netloc,
            url=resolved,
        ),
        True,
    )


@dataclass(frozen=True, slots=True)
class SourceSnapshot:
    id: UUID
    adapter: str
    external_id: str
    url: str
    cursor: str | None
    policy_version: int
    may_store: bool


def _fetch_for(
    provider: str,
    account: str,
    origin: str,
    content_types: tuple[str, ...],
    *,
    budget: GitHubRequestBudget | None = None,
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
            before_request=budget.reserve if budget is not None else None,
        )
        result = AdapterResponse(
            response.status_code, response.headers, response.body, response.url
        )
        if budget is not None:
            now = utc_now()
            if github_rate_limited(result):
                retry_at = github_retry_at(result, now=now)
                if retry_at is None or retry_at <= now:
                    retry_at = now + _GITHUB_RATE_LIMIT_FALLBACK
                await budget.defer_until(retry_at)
                raise SourceRateLimited(retry_at)
            if 200 <= result.status_code < 300 and result.header("x-ratelimit-remaining") == "0":
                reset_at = github_reset_at(result)
                if reset_at is not None and reset_at > now:
                    await budget.defer_until(reset_at)
        return result

    return fetch


def _github_adapter(sessions: async_sessionmaker[AsyncSession], account: str) -> GitHubAdapter:
    return GitHubAdapter(
        _fetch_for(
            "github",
            account,
            API_ORIGIN,
            GITHUB_CONTENT_TYPES,
            budget=GitHubRequestBudget(sessions),
        )
    )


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


async def _read_public_telegram(username: str, *, cursor: str | None) -> SourceBatch:
    return await read_telegram_preview(
        _fetch_for("telegram", f"@{username}", TELEGRAM_PREVIEW_ORIGIN, WEB_CONTENT_TYPES),
        username,
        cursor=cursor,
    )


async def _read_public_source(
    source: SourceSnapshot, *, sessions: async_sessionmaker[AsyncSession]
) -> SourceBatch:
    if source.adapter == "github":
        changelog = github_changelog(source.url, source.external_id)
        adapter = _github_adapter(sessions, str(source.id))
        return await adapter.read_changelog(
            changelog, cursor=source.cursor, include_content=source.may_store
        )
    if source.adapter == "telegram":
        username = telegram_channel_address(source.url)
        if username is None or source.external_id != f"@{username}":
            raise SourceAdapterError("Ожидается подтверждённый адрес предпросмотра Telegram")
        return await _read_public_telegram(username, cursor=source.cursor)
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


async def discover_github_sources(
    sessions: async_sessionmaker[AsyncSession],
    account: str,
    *,
    path: str = DEFAULT_CHANGELOG,
    page: int = 1,
    principal: Principal | None = None,
) -> tuple[list[Source], int | None]:
    if principal is not None:
        authorize(principal, Action.MANAGE_SOURCES)
    adapter = _github_adapter(sessions, account)
    found = await adapter.discover(account, page=page)
    drafts = [_development_draft(candidate, path) for candidate in found.candidates]
    async with sessions.begin() as session:
        sources = [await register_source(session, draft, principal=principal) for draft in drafts]
    return sources, found.next_page


async def resolve_github_source(
    owner: str, repository: str, *, sessions: async_sessionmaker[AsyncSession]
) -> SourceDraft:
    adapter = _github_adapter(sessions, owner)
    candidate = await adapter.public_repository(owner, repository)
    draft = _development_draft(candidate, DEFAULT_CHANGELOG)
    await adapter.verify_changelog(github_changelog(draft.url, draft.external_id))
    return draft


def _development_draft(candidate: GitHubCandidate, path: str) -> SourceDraft:
    config = GitHubSource(
        candidate.owner,
        candidate.repository,
        candidate.default_branch,
        path,
        candidate.repository_id,
    )
    return SourceDraft(
        adapter="github",
        external_id=str(candidate.repository_id),
        display_name=f"{config.owner}/{config.repository}",
        url=f"{candidate.url}/blob/{quote(config.branch, safe='')}/{quote(config.path, safe='/')}",
        kind=SourceKind.DEVELOPMENT,
    )
