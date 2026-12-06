import re
from collections.abc import Mapping
from datetime import timedelta
from urllib.parse import quote, unquote, urlsplit

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.security.access import Action, Principal, authorize
from aelev_media_engine.source_adapters.contracts import (
    AdapterResponse,
    SourceAdapterError,
    SourceBatch,
    SourceRateLimited,
)
from aelev_media_engine.source_adapters.github.budget import GitHubRequestBudget
from aelev_media_engine.source_adapters.github.source import (
    API_HEADERS,
    API_ORIGIN,
    RAW_ORIGIN,
    WEB_ORIGIN,
    GitHubAdapter,
    GitHubCandidate,
    GitHubSource,
    GitHubWebReader,
    github_rate_limited,
    github_repository_address,
    github_reset_at,
    github_retry_at,
)
from aelev_media_engine.source_adapters.runtime import (
    SourceAdapter,
    SourceSnapshot,
    SourceTransport,
)
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.schemas import SourceAccess, SourceDraft, SourceKind
from aelev_media_engine.sources.service import register_source

GITHUB_CONTENT_TYPES = ("application/json", "application/vnd.github+json")
DEFAULT_CHANGELOG = "CHANGELOG.md"
_GITHUB_RATE_LIMIT_FALLBACK = timedelta(minutes=1)
_COMMIT = re.compile(r"[0-9a-f]{40}")


def _github_discovery_adapter(
    sessions: async_sessionmaker[AsyncSession], account: str, transport: SourceTransport
) -> GitHubAdapter:
    budget = GitHubRequestBudget(sessions)
    fetch = transport.fetch_for(
        "github",
        account,
        API_ORIGIN,
        GITHUB_CONTENT_TYPES,
        before_request=budget.reserve,
        adapter_headers=tuple(name for name in API_HEADERS if name.lower().startswith("x-")),
    )

    async def read(url: str, *, headers: Mapping[str, str], max_bytes: int) -> AdapterResponse:
        result = await fetch(url, headers=headers, max_bytes=max_bytes)
        now = transport.clock()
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

    return GitHubAdapter(read)


def _github_web_reader(account: str, transport: SourceTransport) -> GitHubWebReader:
    return GitHubWebReader(
        transport.fetch_for("github", account, WEB_ORIGIN, ("text/html",)),
        transport.fetch_for("github", account, RAW_ORIGIN, ("text/plain",)),
    )


async def _read(
    source: SourceSnapshot, _sessions: async_sessionmaker[AsyncSession], transport: SourceTransport
) -> SourceBatch:
    changelog = github_changelog(source.url, source.external_id)
    reader = _github_web_reader(str(source.id), transport)
    return await reader.read_changelog(
        changelog, cursor=source.cursor, include_content=source.may_store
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


def _github_evidence_matches(source: Source, snapshot: dict[str, object], link: str) -> bool:
    if (
        source.adapter != "github"
        or source.access != SourceAccess.PUBLIC
        or snapshot.get("access") != SourceAccess.PUBLIC
    ):
        return False
    try:
        config = github_changelog(source.url, source.external_id)
        parsed = urlsplit(link)
    except (SourceAdapterError, ValueError):
        return False
    parts = parsed.path.split("/", 5)
    return (
        (parsed.scheme, parsed.netloc) == ("https", "github.com")
        and not parsed.query
        and len(parts) == 6
        and parts[1].casefold() == config.owner.casefold()
        and parts[2].casefold() == config.repository.casefold()
        and parts[3] == "blob"
        and _COMMIT.fullmatch(parts[4]) is not None
        and unquote(parts[5]) == config.path
    )


async def discover_github_sources(
    sessions: async_sessionmaker[AsyncSession],
    account: str,
    *,
    transport: SourceTransport,
    path: str = DEFAULT_CHANGELOG,
    page: int = 1,
    principal: Principal | None = None,
) -> tuple[list[Source], int | None]:
    if principal is not None:
        authorize(principal, Action.MANAGE_SOURCES)
    adapter = _github_discovery_adapter(sessions, account, transport)
    found = await adapter.discover(account, page=page)
    drafts = [_development_draft(candidate, path) for candidate in found.candidates]
    async with sessions.begin() as session:
        sources = [await register_source(session, draft, principal=principal) for draft in drafts]
    return sources, found.next_page


async def resolve_github_source(
    owner: str,
    repository: str,
    *,
    sessions: async_sessionmaker[AsyncSession],
    transport: SourceTransport,
) -> SourceDraft:
    reader = _github_web_reader(owner, transport)
    candidate, sha = await reader.repository(owner, repository)
    draft = _development_draft(candidate, DEFAULT_CHANGELOG)
    await reader.verify_changelog(github_changelog(draft.url, draft.external_id), sha)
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


def _find_repository(address: str) -> tuple[str, str, str]:
    owner, name = github_repository_address(address)
    return owner, name, f"https://github.com/{owner}/{name}"


def _public_development_address(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.hostname == "github.com"


def _repository_prefix(owner: str, name: str) -> str:
    return f"https://github.com/{owner.lower()}/{name.lower()}/blob/"


def _repository_url(changelog: str) -> str:
    path = "/".join(urlsplit(changelog).path.split("/")[:3])
    return f"https://github.com{path}"


SOURCE_ADAPTER = SourceAdapter(
    key="github",
    read=_read,
    poll_seconds=86_400,
    verify_evidence=_github_evidence_matches,
    find_repository=_find_repository,
    resolve_repository=resolve_github_source,
    discover_repositories=discover_github_sources,
    repository_url=_repository_url,
    public_development_address=_public_development_address,
    repository_prefix=_repository_prefix,
)
