from datetime import UTC, datetime
from html.parser import HTMLParser

from aelev_media_engine.source_adapters.contracts import SourceAdapterError, text_value

_SKIP = {"script", "style", "noscript", "template"}
_BLOCK = {"div", "section", "article", "p", "li", "br", "h1", "h2", "h3"}


class DocumentParser(HTMLParser):
    def __init__(self, *, include_text: bool) -> None:
        super().__init__(convert_charrefs=True)
        self._include_text = include_text
        self._blocked: list[str] = []
        self._in_head = False
        self._in_title = False
        self._title: list[str] = []
        self._text: list[str] = []
        self._articles = 0
        self._article_text: list[str] = []
        self.canonical: str | None = None
        self.published: str | None = None
        self.og_image: str | None = None
        self.twitter_image: str | None = None
        self.language: str | None = None

    @property
    def title(self) -> str | None:
        return text_value(" ".join("".join(self._title).split()), max_length=300)

    @property
    def text(self) -> str | None:
        return text_value(" ".join("".join(self._text).split()), max_length=100_000)

    @property
    def article_text(self) -> str | None:
        return text_value(" ".join("".join(self._article_text).split()), max_length=100_000)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP:
            self._blocked.append(tag)
        if self._blocked:
            return
        if tag == "head":
            self._in_head = True
        if tag == "title":
            self._in_title = True
        if tag == "html":
            self.language = dict(attrs).get("lang") or self.language
        if tag == "link":
            attrs_by_name = dict(attrs)
            rel = (attrs_by_name.get("rel") or "").lower().split()
            if "canonical" in rel and self.canonical is None:
                self.canonical = attrs_by_name.get("href")
        if tag == "meta":
            attrs_by_name = dict(attrs)
            key = attrs_by_name.get("property") or attrs_by_name.get("name") or ""
            if self._in_head and key.lower() in {"og:image", "og:image:url"} and not self.og_image:
                self.og_image = attrs_by_name.get("content")
            if self._in_head and key.lower() == "twitter:image" and not self.twitter_image:
                self.twitter_image = attrs_by_name.get("content")
            if key.lower() == "article:published_time" and self.published is None:
                self.published = attrs_by_name.get("content")
        if self._include_text:
            if tag == "article":
                self._articles += 1
            if tag in _BLOCK:
                self._append_text(" ")

    def handle_endtag(self, tag: str) -> None:
        if self._blocked:
            if self._blocked[-1] == tag:
                self._blocked.pop()
            return
        if tag == "head":
            self._in_head = False
        if tag == "title":
            self._in_title = False
        if self._include_text:
            if tag in _BLOCK:
                self._append_text(" ")
            if tag == "article" and self._articles:
                self._articles -= 1

    def handle_data(self, data: str) -> None:
        if self._blocked:
            return
        if self._in_title:
            self._title.append(data)
        elif self._include_text and not self._in_head:
            self._append_text(data)

    def _append_text(self, text: str) -> None:
        self._text.append(text)
        if self._articles:
            self._article_text.append(text)


def parse_html(value: str, *, include_text: bool) -> DocumentParser:
    parser = DocumentParser(include_text=include_text)
    try:
        parser.feed(value)
        parser.close()
    except (ValueError, AssertionError) as error:
        raise SourceAdapterError("Некорректный HTML источника") from error
    return parser


def published_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        result = datetime.fromisoformat(value)
        return result.astimezone(UTC) if result.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def check_page_title(title: str | None) -> None:
    if (title or "").strip(" !.").casefold() in {
        "pristup je blokiran",
        "access denied",
        "access blocked",
        "request blocked",
        "доступ запрещён",
        "доступ заблокирован",
        "attention required! | cloudflare",
    }:
        raise SourceAdapterError("Сайт вернул страницу блокировки вместо публикации")
