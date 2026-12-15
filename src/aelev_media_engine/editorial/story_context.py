"""Фрагменты документов из того же коммита, что и новость."""

import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from aelev_media_engine.editorial.story_quality import ContextFragment, RelatedStory
from aelev_media_engine.security.egress import ExternalRequestError
from aelev_media_engine.source_adapters.contracts import SourceAdapterError, SourceRateLimited
from aelev_media_engine.source_adapters.github.source import GitHubSource, GitHubWebReader

_PIN = re.compile(
    r"/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)/blob/([0-9a-f]{40})/(?:[a-zA-Z0-9_-][a-zA-Z0-9_.-]*/)*CHANGELOG\.md"
)
_LINK = re.compile(r"\[([^\]\n]{1,180})\]\(([a-zA-Z0-9_./-]+\.md)(?:#[^)]*)?\)")
_SEEDS = ("README.md", "SPEC.md", "docs/adr/README.md")


def terms(text: str) -> set[str]:
    return {w[:7] for w in re.findall(r"[a-zа-яё0-9]{4,}", text.casefold())}


def _links(path: str, body: str, query: set[str]) -> dict[str, int]:
    candidates: dict[str, int] = {}
    for line in body.splitlines():
        for _, ref in _LINK.findall(line):
            dest = PurePosixPath(path).parent / ref
            if dest.is_absolute() or ".." in dest.parts or not dest.is_relative_to("docs"):
                continue
            if str(dest) in _SEEDS or len(str(dest)) > 240:
                continue
            score = len(query & terms(line))
            if score:
                candidates[str(dest)] = max(candidates.get(str(dest), 0), score)
    return candidates


def _fragment(base: str, path: str, body: str, query: set[str]) -> ContextFragment | None:
    lines = body.splitlines()
    if not lines:
        return None
    scores = [len(query & terms(line)) for line in lines]
    i = max(range(len(lines)), key=scores.__getitem__)
    if not scores[i]:
        return None
    segment = lines[i]
    if len(segment) > 900:
        positions = [
            m.start() for m in re.finditer(r"[\w]+", segment) if m.group().casefold()[:7] in query
        ]
        offset = max(0, (positions[0] if positions else 0) - 100)
        segment = segment[offset : offset + 900]
    return ContextFragment(url=f"{base}/{path}#L{i + 1}", text=segment)


async def document_context(
    reader: GitHubWebReader, url: str, topic: str
) -> tuple[ContextFragment, ...]:
    parsed = urlsplit(url)
    match = _PIN.fullmatch(parsed.path)
    if not match or parsed.scheme != "https" or parsed.netloc != "github.com" or parsed.query:
        return ()
    owner, repo, sha = match.groups()
    base = f"https://github.com/{owner}/{repo}/blob/{sha}"
    query = terms(topic)
    found = []
    links: dict[str, int] = {}
    pending = list(_SEEDS)
    # Не используем произвольные адреса из ченджлога или ответа модели.
    for path in pending:
        try:
            body = await reader.read_markdown(GitHubSource(owner, repo, sha, path), sha)
        except SourceRateLimited:
            break
        except (SourceAdapterError, ExternalRequestError, TimeoutError):
            body = ""
        if path in _SEEDS:
            links.update(_links(path, body, query))
        if path == _SEEDS[-1]:
            for adr in (True, False):
                options = [p for p in links if p.startswith("docs/adr/") == adr]
                if options:
                    pending.append(max(options, key=links.__getitem__))
        if path != "docs/adr/README.md" and (fragment := _fragment(base, path, body, query)):
            found.append(fragment)
    return tuple(found)


def background(
    documents: tuple[ContextFragment, ...], history: tuple[ContextFragment, ...], topic: str
) -> tuple[ContextFragment, ...]:
    query = terms(topic)
    scores = sorted(
        ((len(query & terms(c.text)), i, c) for i, c in enumerate(history)),
        key=lambda row: (-row[0], row[1]),
    )
    return documents + tuple(c for score, _, c in scores[:3] if score >= 2 and c.url)


def related_stories(stories: list[RelatedStory], topic: str) -> tuple[RelatedStory, ...]:
    """Сравнить с наиболее близкими материалами во всей разрешённой истории."""
    query = terms(topic)
    return tuple(
        sorted(
            stories,
            key=lambda item: len(query & terms(item.title + " " + item.summary)),
            reverse=True,
        )[:24]
    )
