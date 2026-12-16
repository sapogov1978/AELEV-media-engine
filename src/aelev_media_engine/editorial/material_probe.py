import re
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import Message
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit

import pycld2  # type: ignore[import-untyped]

from aelev_media_engine.editorial.models import MaterialLanguage
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalRequestError, request_external
from aelev_media_engine.source_adapters.contracts import https_url
from aelev_media_engine.source_adapters.markup import check_page_title, parse_html

_TELEGRAM_POST = re.compile(r"/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31}/[1-9][0-9]{0,9})/?")
_TELEGRAM_DOMAINS = {"t.me", "telegram.me"}
_HTML = ("text/html", "application/xhtml+xml")
_ESCAPED_TRACKING_SEPARATOR = re.compile(
    r"&(?:amp;)+(?=(?:utm_[^=&;]+|fbclid|gclid)(?:[=&]|$))", re.IGNORECASE
)
_ARTICLE_MARKER = re.compile(
    r"(?:\b(?:(?:explore|read|see|view|open|download)\s+(?:the\s+)?(?:full\s+)?"
    r"(?:report|article|recap|study|research)|full\s+(?:report|article|recap|study))"
    r"|\b(?:(?:читайте|смотрите|прочитайте|откройте)\s+(?:полный\s+|полную\s+)?"
    r"(?:отч[её]т|статью|обзор|исследование)|полный\s+(?:отч[её]т|обзор|текст)|полная\s+статья)"
    r"|\b(?:(?:pročitajte|procitajte|pogledajte|otvorite|preuzmite)\s+"
    r"(?:(?:ceo|celi|cijeli|celokupan|kompletan)\s+)?(?:izveštaj|izvestaj|članak|clanak|pregled|istraživanje)"
    r"|(?:ceo|cijeli|kompletan)\s+(?:izveštaj|izvestaj|članak|clanak|pregled))"
    r"|\b(?:(?:прочитајте|погледајте|отворите|преузмите)\s+)?(?:цео|комплетан)\s+"
    r"(?:извештај|чланак|преглед))\s*[:：–—-]?\s*$",
    re.IGNORECASE,
)
_SHORT_ARTICLE_LABEL = re.compile(r"(?:читай|читайте|read more|pročitajte|procitajte)", re.I)
_ARTICLE_PATHS = frozenset(
    {
        "article",
        "articles",
        "blog",
        "insights",
        "news",
        "paper",
        "papers",
        "posts",
        "report",
        "reports",
        "research",
        "studies",
    }
)
_NONARTICLE_PATHS = frozenset(
    {
        "asset",
        "assets",
        "coins",
        "currencies",
        "dashboard",
        "dashboards",
        "exchange",
        "exchanges",
        "market",
        "markets",
        "portfolio",
        "price",
        "person",
        "persons",
        "profile",
        "profiles",
        "tickers",
        "watchlist",
    }
)
_SOCIAL_HOSTS = frozenset(
    {
        "t.me",
        "telegram.me",
        "x.com",
        "twitter.com",
        "facebook.com",
        "instagram.com",
        "linkedin.com",
        "youtube.com",
        "youtu.be",
    }
)


def _article_path(url: str) -> tuple[bool, bool]:
    address = urlsplit(url)
    host = (address.hostname or "").removeprefix("www.")
    parts = address.path.casefold().strip("/").split("/")
    if len(parts) > 1 and parts[0] in {"en", "ru", "sr", "sr-latn"}:
        parts = parts[1:]
    blocked = host in _SOCIAL_HOSTS or parts[0] in _NONARTICLE_PATHS
    blocked = blocked or parts[-1] in _NONARTICLE_PATHS
    return (not blocked and bool(parts[-1])), any(part in _ARTICLE_PATHS for part in parts[:-1])


@dataclass(frozen=True, slots=True)
class _TextLink:
    url: str
    primary: bool


class _TelegramPost(HTMLParser):
    def __init__(self, identity: str) -> None:
        super().__init__(convert_charrefs=True)
        self.identity = identity.lower()
        self.depth = 0
        self.card = 0
        self.content = 0
        self.links: set[str] = set()
        self.text_links: list[_TextLink] = []
        self.text: list[str] = []
        self._line = ""
        self._link: tuple[str, bool, list[str]] | None = None
        self.matches = 0
        self.nested_card = False
        self.date_link = False
        self.date_count = 0
        self.published_at: datetime | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        if tag == "div":
            self.depth += 1
            classes = (fields.get("class") or "").split()
            if self.card and fields.get("data-post"):
                self.nested_card = True
            if (fields.get("data-post") or "").lower() == self.identity:
                self.matches += 1
                self.card = self.depth
            if self.card and "tgme_widget_message_text" in classes:
                self.content = self.depth
                self._line = ""
        elif tag == "br" and self.content:
            self._line = ""
        elif tag == "a" and self.card and (url := fields.get("href")):
            if "tgme_widget_message_date" in (fields.get("class") or "").split():
                self.date_link = url.lower() == f"https://t.me/{self.identity}"
            if not self.content:
                return
            try:
                if urlsplit(https_url(url)).hostname not in _TELEGRAM_DOMAINS:
                    self.links.add(url)
                    if "hidden" not in fields and "display:none" not in (
                        fields.get("style") or ""
                    ).lower().replace(" ", ""):
                        self._link = (url, bool(_ARTICLE_MARKER.search(self._line)), [])
            except ValueError:
                pass
        elif tag == "time" and self.card and self.date_link:
            self.date_count += 1
            try:
                published = datetime.fromisoformat(fields.get("datetime") or "")
                if published.tzinfo is not None:
                    self.published_at = published.astimezone(UTC)
            except ValueError:
                pass

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self.date_link = False
            if self._link is not None:
                url, primary, label = self._link
                visible_label = " ".join("".join(label).split())
                if visible_label:
                    self.text_links.append(
                        _TextLink(
                            url,
                            primary
                            or bool(_ARTICLE_MARKER.fullmatch(visible_label))
                            or bool(_SHORT_ARTICLE_LABEL.fullmatch(visible_label)),
                        )
                    )
                self._link = None
        if tag == "div":
            if self.depth == self.content:
                self.content = 0
            if self.depth == self.card:
                self.card = 0
                self.date_link = False
            self.depth = max(0, self.depth - 1)

    def handle_data(self, data: str) -> None:
        if self.content:
            self.text.append(data)
            self._line = (self._line + data).rsplit("\n", 1)[-1][-300:]
            if self._link is not None:
                self._link[2].append(data)


def _known_language(value: str | None) -> MaterialLanguage | None:
    if value:
        try:
            if value.lower() not in {"un", "xx"}:
                return MaterialLanguage(MaterialLanguage(value.replace("_", "-")).base)
        except ValueError:
            pass
    return None


def detect_material_language(
    text: str | None, declared: str | None = None
) -> MaterialLanguage | None:
    hint = _known_language(declared)
    if not text or not text.strip():
        return None
    sample = text[:12_000].replace("\x00", "")
    try:
        reliable, _, candidates = pycld2.detect(sample, isPlainText=True)
    except (pycld2.error, UnicodeError):
        return None
    _, code, coverage, _ = candidates[0]
    if reliable and coverage >= 85:
        if hint is not None and (hint.base == code or hint.base == "sr" and code in {"hr", "bs"}):
            return hint
        return _known_language(code)
    return None


async def _fetch_page(url: str, *, exact: bool) -> str | None:
    try:
        address = urlsplit(https_url(url))
        response = await request_external(
            CredentialScope("material-language", "public-page", "read"),
            url,
            allowed_origins=(f"{address.scheme}://{address.netloc}",),
            allowed_content_types=_HTML,
            max_body_bytes=(2 * 1024 if exact else 512) * 1024,
            max_redirects=0 if exact else 2,
            timeout_seconds=4 if exact else 2,
        )
        if response.status_code != 200:
            return None
        if exact and _article_identity(response.url) != _article_identity(url):
            return None
        content = Message()
        content["content-type"] = response.headers.get("content-type", "text/html")
        return response.body.decode(content.get_content_charset() or "utf-8-sig")
    except (ExternalRequestError, LookupError, ValueError, UnicodeError):
        return None


async def fetch_material_page(url: str) -> str | None:
    return await _fetch_page(url, exact=False)


async def fetch_linked_article_page(url: str) -> str | None:
    return await _fetch_page(url, exact=True)


@dataclass(frozen=True, slots=True)
class TelegramMaterial:
    text: str
    links: tuple[str, ...]
    primary_article_url: str | None = None
    ambiguous_article: bool = False
    published_at: datetime | None = None


class TelegramMaterialUnavailable(RuntimeError):
    pass


def _primary_article(links: list[_TextLink]) -> tuple[str | None, bool]:
    explicit = {link.url for link in links if link.primary and _article_path(link.url)[0]}
    eligible = {link.url for link in links if _article_path(link.url)[0]}
    candidates = explicit or {url for url in eligible if _article_path(url)[1]}
    if not candidates and len(eligible) == 1:
        candidates = eligible
    if len(candidates) != 1:
        return None, len(candidates) > 1
    return next(iter(candidates)), False


async def read_forwarded_telegram_material(
    source_url: str, published_at: datetime | None, *, require_text: bool = True
) -> TelegramMaterial | None:
    address = urlsplit(source_url)
    match = _TELEGRAM_POST.fullmatch(address.path)
    if (address.scheme, address.netloc) != ("https", "t.me") or match is None:
        return None
    original = await fetch_material_page(f"https://t.me/{match[1]}?embed=1")
    if original is None:
        raise TelegramMaterialUnavailable
    post = _TelegramPost(match[1])
    try:
        post.feed(original)
        post.close()
    except (ValueError, AssertionError, OverflowError):
        return None
    text = " ".join(" ".join(post.text).split())[:12_000]
    if (
        post.matches != 1
        or post.card
        or post.nested_card
        or post.date_count != 1
        or post.published_at is None
        or (published_at is not None and post.published_at != published_at)
    ):
        return None
    if not text and require_text:
        raise TelegramMaterialUnavailable
    primary, ambiguous = _primary_article(post.text_links)
    return TelegramMaterial(text, tuple(sorted(post.links)), primary, ambiguous, post.published_at)


@dataclass(frozen=True, slots=True)
class LinkedArticle:
    title: str
    text: str
    language: MaterialLanguage | None


class LinkedArticleUnavailable(RuntimeError):
    pass


_PAGE_VOID = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_PAGE_BLOCK = frozenset(
    {"blockquote", "br", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "p", "section"}
)
_PAGE_SKIP = frozenset(
    {"aside", "footer", "head", "nav", "noscript", "script", "style", "template"}
)


@dataclass
class _ArticleSection:
    depth: int
    priority: int
    parts: list[str]
    headings: int = 0


class _ArticleProse(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._nodes: list[tuple[str, bool]] = []
        self._active: list[_ArticleSection] = []
        self._closed: list[_ArticleSection] = []
        self._article_meta = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        if tag == "meta" and fields.get("property") == "og:type":
            self._article_meta |= fields.get("content") == "article"
        hidden = (
            tag in _PAGE_SKIP
            or "hidden" in fields
            or fields.get("aria-hidden") == "true"
            or "display:none" in (fields.get("style") or "").lower().replace(" ", "")
            or (bool(self._nodes) and self._nodes[-1][1])
        )
        if tag not in _PAGE_VOID:
            self._nodes.append((tag, hidden))
        if hidden:
            return
        if tag not in _PAGE_VOID and "articleBody" in (fields.get("itemprop") or "").split():
            self._active.append(_ArticleSection(len(self._nodes), 2, []))
        elif tag in ("article", "main"):
            self._active.append(_ArticleSection(len(self._nodes), int(tag == "article"), []))
        if tag == "h1":
            for section in self._active:
                section.headings += 1
        if tag in _PAGE_BLOCK:
            self.handle_data(" ")

    def handle_endtag(self, tag: str) -> None:
        match = next(
            (i for i in range(len(self._nodes) - 1, -1, -1) if self._nodes[i][0] == tag), None
        )
        if match is None:
            return
        if tag in _PAGE_BLOCK:
            self.handle_data(" ")
        while self._active and self._active[-1].depth > match:
            section = self._active.pop()
            if section.depth == match + 1:
                self._closed.append(section)
        del self._nodes[match:]

    def handle_data(self, data: str) -> None:
        if self._nodes and not self._nodes[-1][1]:
            for section in self._active:
                section.parts.append(data)

    def prose(self) -> str | None:
        possible = [
            section
            for section in self._closed
            if section.priority or (self._article_meta and section.headings == 1)
        ]
        if not possible:
            return None
        priority = max(section.priority for section in possible)
        selected = [section for section in possible if section.priority == priority]
        if len(selected) != 1:
            return None
        text = " ".join("".join(selected[0].parts).split())[:12_000]
        return text if len(text) >= 80 else None


def _article_identity(url: str) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    address = urlsplit(https_url(url))
    query = _ESCAPED_TRACKING_SEPARATOR.sub("&", address.query)
    arguments = tuple(
        (name, value)
        for name, value in parse_qsl(query, keep_blank_values=True)
        if not name.casefold().startswith("utm_") and name.casefold() not in {"fbclid", "gclid"}
    )
    return address.hostname or "", address.path.rstrip("/"), arguments


def same_article(url: str, other: str) -> bool:
    return _article_identity(url) == _article_identity(other)


async def read_linked_article(url: str) -> LinkedArticle:
    body = await fetch_linked_article_page(url)
    if body is None:
        raise LinkedArticleUnavailable
    return _parse_linked_article(url, body)


def _parse_linked_article(url: str, body: str) -> LinkedArticle:
    try:
        page = parse_html(body, include_text=False)
        check_page_title(page.title)
        if page.canonical and not same_article(url, urljoin(url, page.canonical)):
            raise LinkedArticleUnavailable
        reader = _ArticleProse()
        reader.feed(body)
        reader.close()
        text = reader.prose()
    except (ValueError, AssertionError):
        raise LinkedArticleUnavailable from None
    if not page.title or not text:
        raise LinkedArticleUnavailable
    return LinkedArticle(page.title, text, detect_material_language(text, page.language))


async def inspect_material(
    source_url: str,
    article_url: str | None = None,
    *,
    language: MaterialLanguage | None = None,
) -> tuple[str | None, MaterialLanguage | None]:
    source = urlsplit(source_url)
    match = _TELEGRAM_POST.fullmatch(source.path) if source.hostname in _TELEGRAM_DOMAINS else None
    if article_url is None and match is not None:
        original = await fetch_material_page(f"https://t.me/{match[1]}?embed=1")
        if original:
            post = _TelegramPost(match[1])
            try:
                post.feed(original)
                post.close()
            except (ValueError, AssertionError):
                return None, language
            if post.matches == 1 and not post.card and not post.nested_card:
                article_url, _ambiguous = _primary_article(post.text_links)
                if article_url is not None:
                    address = urlsplit(article_url)
                    query = _ESCAPED_TRACKING_SEPARATOR.sub("&", address.query)
                    article_url = urlunsplit(address._replace(query=query))
            if not post.links and not post.nested_card and post.matches == 1:
                return None, language or detect_material_language(" ".join(post.text))
        if article_url is None:
            return None, language
    if language is not None:
        return article_url, language
    material_url = article_url or source_url
    if urlsplit(material_url).hostname in _TELEGRAM_DOMAINS:
        return article_url, None
    body = await fetch_material_page(material_url)
    if not body:
        return article_url, None
    try:
        page = parse_html(body, include_text=True)
        if (
            match is not None
            and page.canonical
            and _article_identity(urljoin(material_url, page.canonical))
            != _article_identity(material_url)
        ):
            return article_url, None
    except ValueError:
        return article_url, None
    text = page.article_text or page.text or page.title
    detected = detect_material_language(text, page.language)
    declared = _known_language(page.language)
    if (
        detected is None
        and declared is not None
        and page.article_text
        and detect_material_language(page.article_text[:2_000], page.language) == declared
        and detect_material_language(page.title, page.language) == declared
    ):
        detected = declared
    return article_url, detected


async def resolve_public_article(url: str) -> tuple[str, LinkedArticle] | None:
    """Получить статью без учётных данных. Транспорт проверяет каждый переход."""
    try:
        response = await request_external(
            CredentialScope("material-language", "public-page", "read"),
            https_url(url),
            allowed_content_types=_HTML,
            max_body_bytes=2 * 1024 * 1024,
            max_redirects=4,
            timeout_seconds=6,
        )
        if response.status_code != 200:
            return None
        final = https_url(response.url)
        content = Message()
        content["content-type"] = response.headers.get("content-type", "text/html")
        body = response.body.decode(content.get_content_charset() or "utf-8-sig")
        return final, _parse_linked_article(final, body)
    except (ExternalRequestError, LookupError, ValueError, LinkedArticleUnavailable, TimeoutError):
        return None
