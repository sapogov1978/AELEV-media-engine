import re
from urllib.parse import quote, unquote, urlsplit

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.source_adapters.contracts import SourceAdapterError, SourceBatch
from aelev_media_engine.source_adapters.github.source import (
    RAW_ORIGIN,
    WEB_ORIGIN,
    GitHubSource,
    GitHubWebReader,
    github_repository_address,
)
from aelev_media_engine.source_adapters.runtime import (
    SourceAdapter,
    SourceSnapshot,
    SourceTransport,
)
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.schemas import SourceAccess, SourceDraft, SourceKind

DEFAULT_CHANGELOG = "CHANGELOG.md"
_COMMIT = re.compile(r"[0-9a-f]{40}")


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


async def resolve_github_source(
    owner: str,
    repository: str,
    *,
    sessions: async_sessionmaker[AsyncSession],
    transport: SourceTransport,
) -> SourceDraft:
    reader = _github_web_reader(owner, transport)
    current, sha = await reader.repository(owner, repository)
    config = GitHubSource(
        current.owner,
        current.repository,
        current.default_branch,
        DEFAULT_CHANGELOG,
        current.repository_id,
    )
    await reader.verify_changelog(config, sha)
    branch = quote(config.branch, safe="")
    path = quote(config.path, safe="/")
    return SourceDraft(
        adapter="github",
        external_id=str(current.repository_id),
        display_name=f"{config.owner}/{config.repository}",
        url=f"{current.url}/blob/{branch}/{path}",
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
    repository_url=_repository_url,
    public_development_address=_public_development_address,
    repository_prefix=_repository_prefix,
)
