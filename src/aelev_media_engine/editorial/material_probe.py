import re
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import Message
from html.parser import HTMLParser
from urllib.parse import urlsplit

import pycld2  # type: ignore[import-untyped]

from aelev_media_engine.editorial.models import MaterialLanguage
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalRequestError, request_external
from aelev_media_engine.source_adapters.contracts import https_url
from aelev_media_engine.source_adapters.markup import parse_html

_TELEGRAM_POST = re.compile(r"/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31}/[1-9][0-9]{0,9})/?")
_TELEGRAM_DOMAINS = {"t.me", "telegram.me"}
_HTML = ("text/html", "application/xhtml+xml")


class _TelegramPost(HTMLParser):
    def __init__(self, identity: str) -> None:
        super().__init__(convert_charrefs=True)
        self.identity = identity.lower()
        self.depth = 0
        self.card = 0
        self.content = 0
        self.links: set[str] = set()
        self.text: list[str] = []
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
        elif tag == "a" and self.card and (url := fields.get("href")):
            if "tgme_widget_message_date" in (fields.get("class") or "").split():
                self.date_link = url.lower() == f"https://t.me/{self.identity}"
            if not self.content:
                return
            try:
                if urlsplit(https_url(url)).hostname not in _TELEGRAM_DOMAINS:
                    self.links.add(url)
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


def _known_language(value: str | None) -> MaterialLanguage | None:
    if value:
        try:
            return MaterialLanguage(value.strip().lower().replace("_", "-").split("-", 1)[0])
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
        if hint is MaterialLanguage.SR and code in {"hr", "bs", "sr"}:
            return hint
        return _known_language(code)
    return None


async def fetch_material_page(url: str) -> str | None:
    try:
        address = urlsplit(https_url(url))
        response = await request_external(
            CredentialScope("material-language", "public-page", "read"),
            url,
            allowed_origins=(f"{address.scheme}://{address.netloc}",),
            allowed_content_types=_HTML,
            max_body_bytes=512 * 1024,
            max_redirects=2,
            timeout_seconds=2,
        )
        if response.status_code != 200:
            return None
        content = Message()
        content["content-type"] = response.headers.get("content-type", "text/html")
        return response.body.decode(content.get_content_charset() or "utf-8-sig")
    except (ExternalRequestError, LookupError, ValueError, UnicodeError):
        return None


@dataclass(frozen=True, slots=True)
class TelegramMaterial:
    text: str
    links: tuple[str, ...]


class TelegramMaterialUnavailable(RuntimeError):
    pass


async def read_forwarded_telegram_material(
    source_url: str, published_at: datetime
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
        or post.published_at != published_at
    ):
        return None
    if not text:
        raise TelegramMaterialUnavailable
    return TelegramMaterial(text, tuple(sorted(post.links)))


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
            if len(post.links) == 1:
                article_url = next(iter(post.links))
            elif not post.links:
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
    except ValueError:
        return article_url, None
    return article_url, detect_material_language(
        page.article_text or page.text or page.title, page.language
    )
