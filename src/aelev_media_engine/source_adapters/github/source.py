import re
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from aelev_media_engine.source_adapters.contracts import (
    AdapterResponse,
    Fetch,
    SourceAdapterError,
    SourceBatch,
    SourceRateLimited,
    SourceRecord,
    SourceUnavailable,
    https_url,
    json_value,
    object_value,
    revision_digest,
    text_value,
)

API_ORIGIN = "https://api.github.com"
WEB_ORIGIN = "https://github.com"
RAW_ORIGIN = "https://raw.githubusercontent.com"
API_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2026-03-10",
}
_MAX_LIST_BYTES = 2 * 1024 * 1024
_MAX_REPOSITORY_PAGE_BYTES = 2 * 1024 * 1024
_MAX_FILE_BYTES = 1024 * 1024
_MAX_RECORDS = 200
_OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})\Z")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}\Z")
_SHA = re.compile(r"[a-f0-9]{40}\Z")
_NEXT_LINK = re.compile(r'<([^>]+)>\s*;\s*rel\s*=\s*"?next"?(?:\s*[,;]|\s*$)')
_USER_REPOS = re.compile(r"/user/[1-9][0-9]*/repos\Z")
_SECTION = re.compile(r"^ {0,3}##[ \t]+(.+?)\s*$")
_LIST_ITEM = re.compile(r"^[-+*][ \t]+(.*)$")
_ISO_DATE = re.compile(r"(?:^|\D)(\d{4}-\d{2}-\d{2})(?!\d)")
_LEADING_DATE = re.compile(r"^\[?\d{4}-\d{2}-\d{2}(?:\]|\s|$)")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def github_repository_address(url: str) -> tuple[str, str]:
    if url.lower().startswith("github.com/"):
        url = f"https://{url}"
    parsed = urlsplit(https_url(url))
    parts = parsed.path.removesuffix("/").split("/")
    if parsed.netloc.lower() != "github.com" or len(parts) != 3:
        raise SourceAdapterError(
            "Введите адрес репозитория вида https://github.com/владелец/репозиторий"
        )
    _, owner, repository = parts
    if repository.lower().endswith(".git"):
        repository = repository[:-4]
    _repository_endpoint(owner, repository)
    return owner, repository


@dataclass(frozen=True, slots=True)
class GitHubSource:
    owner: str
    repository: str
    branch: str
    path: str
    repository_id: int | None = None

    def __post_init__(self) -> None:
        _repository_endpoint(self.owner, self.repository)
        for part in (self.branch, self.path):
            _encoded_path(part)
        if self.repository_id is not None:
            _repository_id(self.repository_id)


@dataclass(frozen=True, slots=True)
class GitHubCandidate:
    repository_id: int
    owner: str
    repository: str
    default_branch: str
    url: str


@dataclass(frozen=True, slots=True)
class GitHubDiscoveryPage:
    candidates: tuple[GitHubCandidate, ...]
    next_page: int | None


class GitHubAdapter:
    def __init__(self, fetch: Fetch) -> None:
        self._fetch = fetch

    async def discover(self, account: str, *, page: int = 1) -> GitHubDiscoveryPage:
        if not _OWNER.fullmatch(account) or not 1 <= page <= 10_000:
            raise SourceAdapterError("Некорректный аккаунт или страница GitHub")
        endpoint = f"/users/{account}/repos"
        query = urlencode({"type": "owner", "per_page": 100, "page": page})
        response = await self._get(f"{endpoint}?{query}", max_bytes=_MAX_LIST_BYTES)
        data = json_value(response.body)
        if not isinstance(data, list):
            raise SourceAdapterError("Ожидается страница репозиториев GitHub")
        candidates = []
        for raw in data:
            repository = object_value(raw)
            if not _is_public(repository):
                continue
            candidate = _candidate(repository)
            if candidate.owner.casefold() == account.casefold():
                candidates.append(candidate)
        return GitHubDiscoveryPage(
            tuple(candidates),
            _next_page(response.header("link"), endpoint=endpoint, current=page),
        )

    async def _get(self, endpoint: str, *, max_bytes: int) -> AdapterResponse:
        response = await self._fetch(
            f"{API_ORIGIN}{endpoint}", headers=API_HEADERS, max_bytes=max_bytes
        )
        if github_rate_limited(response):
            raise SourceRateLimited(github_retry_at(response))
        if response.status_code in (401, 404, 410, 451):
            raise SourceUnavailable("Публичный ресурс GitHub недоступен")
        if response.status_code != 200 or len(response.body) > max_bytes:
            raise SourceAdapterError("Не удалось прочитать ответ GitHub")
        return response


class _RepositoryPage(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._capture = False
        self.payloads: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script":
            fields = dict(attrs)
            self._capture = (
                fields.get("type") == "application/json"
                and fields.get("data-target") == "react-app.embeddedData"
            )

    def handle_data(self, data: str) -> None:
        if self._capture:
            self.payloads.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._capture = False


class GitHubWebReader:
    def __init__(self, page_fetch: Fetch, raw_fetch: Fetch) -> None:
        self._page_fetch = page_fetch
        self._raw_fetch = raw_fetch

    async def repository(
        self, owner: str, name: str, *, branch: str | None = None
    ) -> tuple[GitHubCandidate, str]:
        path = _repository_endpoint(owner, name).removeprefix("/repos")
        if branch is not None:
            path += f"/tree/refs/heads/{_encoded_path(branch)}"
        response = await self._get(
            self._page_fetch,
            WEB_ORIGIN + path,
            accept="text/html",
            max_bytes=_MAX_REPOSITORY_PAGE_BYTES,
        )
        page = _RepositoryPage()
        page.feed(response.body.decode("utf-8", errors="replace"))
        page.close()
        for embedded in page.payloads:
            document = object_value(json_value(embedded.encode()))
            payload = object_value(document.get("payload", {}))
            layout = object_value(payload.get("codeViewLayoutRoute", payload))
            if "repo" in layout:
                return _web_repository(layout, response.url, branch)
        raise SourceAdapterError("Страница GitHub не содержит данных репозитория")

    async def verify_changelog(self, source: GitHubSource, sha: str) -> None:
        try:
            await self._read_changelog_file(source, sha)
        except SourceUnavailable:
            raise SourceUnavailable("В основной ветке репозитория не найден CHANGELOG.md") from None

    async def read_changelog(
        self,
        source: GitHubSource,
        *,
        cursor: str | None = None,
        include_content: bool = False,
    ) -> SourceBatch:
        current, sha = await self.repository(source.owner, source.repository, branch=source.branch)
        if (
            current.owner.casefold() != source.owner.casefold()
            or current.repository.casefold() != source.repository.casefold()
            or source.repository_id not in (None, current.repository_id)
        ):
            raise SourceUnavailable("Репозиторий GitHub не совпадает с подтверждённым")

        if sha == cursor:
            return SourceBatch((), sha)

        document = await self._read_changelog_file(source, sha)
        base = (
            f"https://github.com/{current.owner}/{current.repository}/blob/{sha}/"
            f"{_encoded_path(source.path)}"
        )
        records = _changelog_records(document, base, include_content=include_content)
        return SourceBatch(records, sha, advance_cursor=True, initial_complete=True)

    async def _read_changelog_file(self, source: GitHubSource, ref: str) -> str:
        repository = _repository_endpoint(source.owner, source.repository).removeprefix("/repos")
        path = _encoded_path(source.path)
        address = f"{RAW_ORIGIN}{repository}/{_commit_sha(ref)}/{path}"
        file = await self._get(
            self._raw_fetch, address, accept="text/plain", max_bytes=_MAX_FILE_BYTES
        )
        if file.url != address:
            raise SourceAdapterError("GitHub изменил адрес файла ченджлога")
        try:
            return file.body.decode("utf-8-sig")
        except UnicodeError:
            raise SourceAdapterError("Некорректная кодировка ченджлога GitHub") from None

    @staticmethod
    async def _get(fetch: Fetch, url: str, *, accept: str, max_bytes: int) -> AdapterResponse:
        response = await fetch(url, headers={"Accept": accept}, max_bytes=max_bytes)
        if github_rate_limited(response):
            now = datetime.now(UTC)
            retry = github_retry_at(response, now=now)
            raise SourceRateLimited(retry if retry and retry > now else now + timedelta(minutes=1))
        if response.status_code in (401, 404, 410, 451):
            raise SourceUnavailable("Публичный ресурс GitHub недоступен")
        if urlsplit(response.url).path == "/login":
            raise SourceUnavailable("Репозиторий GitHub недоступен публично")
        if response.status_code != 200 or len(response.body) > max_bytes:
            raise SourceAdapterError("Не удалось прочитать ответ GitHub")
        return response


def _web_repository(
    layout: Mapping[str, object], final_url: str, branch: str | None
) -> tuple[GitHubCandidate, str]:
    repository = object_value(layout["repo"])
    if repository.get("public") is not True or repository.get("private") is not False:
        raise SourceUnavailable("Репозиторий GitHub недоступен публично")
    if repository.get("isEmpty") is True:
        raise SourceUnavailable("В основной ветке репозитория не найден CHANGELOG.md")
    candidate = _candidate(
        {
            "id": repository.get("id"),
            "owner": {"login": repository.get("ownerLogin")},
            "name": repository.get("name"),
            "default_branch": repository.get("defaultBranch"),
        }
    )
    expected_path = urlsplit(candidate.url).path
    redirect = urlsplit(final_url)
    final_path = unquote(redirect.path).removesuffix("/")
    final_repository = "/".join(final_path.split("/")[:3])
    if (redirect.scheme, redirect.netloc) != ("https", "github.com") or (
        final_repository.casefold() != expected_path.casefold()
    ):
        raise SourceAdapterError("GitHub вернул страницу другого репозитория")
    ref = object_value(layout.get("refInfo"))
    expected_ref = f"refs/heads/{branch}" if branch is not None else candidate.default_branch
    if ref.get("name") != expected_ref:
        raise SourceAdapterError("GitHub не подтвердил ожидаемую ветку")
    return candidate, _commit_sha(ref.get("currentOid"))


def github_push_identity(payload: bytes) -> int:
    """Получить ID репозитория подтверждённой доставки push для поиска источника."""
    return _repository_id(
        object_value(object_value(json_value(payload)).get("repository")).get("id")
    )


def github_changelog_push(payload: bytes, source: GitHubSource) -> bool:
    """Решить, нужна ли синхронизация после проверенного webhook GitHub push."""
    push = object_value(json_value(payload))
    repository = object_value(push.get("repository"))
    name = repository.get("full_name")
    if (
        not isinstance(name, str)
        or name.casefold() != f"{source.owner}/{source.repository}".casefold()
        or source.repository_id not in (None, _repository_id(repository.get("id")))
        or push.get("ref") != f"refs/heads/{source.branch}"
    ):
        return False
    if (
        any(push.get(flag) is True for flag in ("created", "deleted", "forced"))
        or repository.get("private") is True
    ):
        return True

    commits = push.get("commits")
    size = push.get("size")
    if (
        not isinstance(commits, list)
        or not commits
        or len(commits) >= 2048
        or (isinstance(size, int) and size > len(commits))
    ):
        return True
    for item in commits:
        if not isinstance(item, dict):
            return True
        for field in ("added", "modified", "removed"):
            paths = item.get(field)
            if (
                not isinstance(paths, list)
                or any(not isinstance(path, str) for path in paths)
                or source.path in paths
            ):
                return True
    return False


def _repository_endpoint(owner: str, name: str) -> str:
    if not _OWNER.fullmatch(owner) or not _REPOSITORY.fullmatch(name) or name in {".", ".."}:
        raise SourceAdapterError("Некорректное имя репозитория GitHub")
    return f"/repos/{owner}/{name}"


def _repository_id(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 < value < 2**63:
        raise SourceAdapterError("GitHub не вернул идентификатор репозитория")
    return value


def _is_public(repository: dict[str, object]) -> bool:
    return repository.get("private") is False and repository.get("visibility", "public") == "public"


def _candidate(repository: dict[str, object]) -> GitHubCandidate:
    owner = object_value(repository.get("owner")).get("login")
    name = repository.get("name")
    branch = repository.get("default_branch")
    if not isinstance(owner, str) or not isinstance(name, str) or not isinstance(branch, str):
        raise SourceAdapterError("GitHub не вернул имя репозитория или ветки")
    _repository_endpoint(owner, name)
    _encoded_path(branch)
    return GitHubCandidate(
        _repository_id(repository.get("id")),
        owner,
        name,
        branch,
        f"https://github.com/{owner}/{name}",
    )


def _encoded_path(value: str) -> str:
    parts = value.split("/")
    if (
        any(part in {"", ".", ".."} for part in parts)
        or any(ord(character) < 32 or character == "\\" for character in value)
        or len(value) > 1000
    ):
        raise SourceAdapterError("Некорректная ветка или путь GitHub")
    return "/".join(quote(part, safe="") for part in parts)


def _commit_sha(value: object) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise SourceAdapterError("GitHub не вернул полный SHA коммита")
    return value


def _next_page(value: str | None, *, endpoint: str, current: int) -> int | None:
    match = _NEXT_LINK.search(value or "")
    if match is None:
        return None
    try:
        url = urlsplit(match[1])
        query = parse_qs(url.query, max_num_fields=10)
        pages = query.get("page", [])
        if (
            url.scheme != "https"
            or url.netloc != "api.github.com"
            or (url.path.casefold() != endpoint.casefold() and not _USER_REPOS.fullmatch(url.path))
            or len(pages) != 1
            or not pages[0].isascii()
            or not pages[0].isdecimal()
            or not current < int(pages[0]) <= 10_000
        ):
            raise ValueError
    except ValueError as error:
        raise SourceAdapterError("GitHub вернул некорректную ссылку следующей страницы") from error
    return int(pages[0])


def github_rate_limited(response: AdapterResponse) -> bool:
    return response.status_code == 429 or (
        response.status_code == 403
        and (
            response.header("x-ratelimit-remaining") == "0"
            or response.header("retry-after") is not None
        )
    )


def github_reset_at(response: AdapterResponse) -> datetime | None:
    reset = response.header("x-ratelimit-reset")
    if reset is not None and reset.isascii() and reset.isdecimal() and len(reset) <= 11:
        return datetime.fromtimestamp(int(reset), UTC)
    return None


def github_retry_at(response: AdapterResponse, *, now: datetime | None = None) -> datetime | None:
    reset_at = github_reset_at(response)
    seconds = response.header("retry-after")
    if seconds is not None and seconds.isascii() and seconds.isdecimal() and len(seconds) <= 8:
        retry_at = (now if now is not None else datetime.now(UTC)) + timedelta(seconds=int(seconds))
        if reset_at is not None and response.header("x-ratelimit-remaining") == "0":
            return max(reset_at, retry_at)
        return retry_at
    return reset_at


@dataclass(frozen=True, slots=True)
class _Entry:
    line: int
    title: str
    date_only: bool


def _entries(lines: list[str]) -> Iterator[_Entry]:
    fence: str | None = None
    section = False
    for index, line in enumerate(lines):
        fence_match = _FENCE.match(line)
        if fence_match:
            marker = fence_match[1]
            if fence is None:
                fence = marker
            elif marker.startswith(fence):
                fence = None
            continue
        if fence is not None:
            continue
        heading = _SECTION.fullmatch(line)
        if heading:
            section = True
            title = heading[1].strip()
            if title:
                yield _Entry(index, title, bool(re.fullmatch(r"\[?\d{4}-\d{2}-\d{2}\]?", title)))
        elif not section and (item := _LIST_ITEM.fullmatch(line)):
            title = item[1].strip()
            yield _Entry(index, title if _LEADING_DATE.match(title) else "", True)


def _changelog_records(
    document: str, base: str, *, include_content: bool
) -> tuple[SourceRecord, ...]:
    lines = document.splitlines()
    entries = list(_entries(lines))
    names = Counter(entry.title.casefold() for entry in entries)
    records: dict[str, SourceRecord] = {}
    for index, entry in enumerate(entries):
        if not entry.title:
            continue
        stop = entries[index + 1].line if index + 1 < len(entries) else len(lines)
        while stop > entry.line + 1 and not lines[stop - 1].strip():
            stop -= 1
        body = "\n".join(lines[entry.line : stop]).strip()
        revision = revision_digest(body)
        identity = entry.title.casefold()
        if entry.date_only or names[identity] > 1:
            identity = revision_digest(identity, revision)
        external_id = revision_digest("github-changelog", identity)
        published_at = _published_at(entry.title)
        start = entry.line + 1
        anchor = f"L{start}" if start == stop else f"L{start}-L{stop}"
        title = text_value(entry.title, max_length=300)
        if not include_content and _LIST_ITEM.fullmatch(lines[entry.line]):
            date_label = published_at.date().isoformat() if published_at is not None else ""
            title = f"Запись ченджлога {date_label}".strip()
        records.setdefault(
            external_id,
            SourceRecord(
                external_id=external_id,
                revision=revision,
                url=https_url(f"{base}#{anchor}"),
                published_at=published_at,
                title=title,
                text=text_value(body, max_length=100_000) if include_content else None,
            ),
        )
    if not records or len(records) > _MAX_RECORDS:
        raise SourceAdapterError("В ченджлоге нет записей или превышен лимит первичного импорта")
    return tuple(records.values())


def _published_at(heading: str) -> datetime | None:
    if (
        heading.lstrip("[")
        .casefold()
        .startswith(("unreleased", "ещё не выпущено", "еще не выпущено"))
    ):
        return None
    match = _ISO_DATE.search(heading)
    if match is None:
        return None
    try:
        return datetime.combine(date.fromisoformat(match[1]), time(), tzinfo=UTC)
    except ValueError:
        return None
