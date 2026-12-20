"""Разбор архива и оригиналов Народного банка Сербии."""

import re
from dataclasses import dataclass
from datetime import date, datetime
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urljoin, urlsplit

from aelev_media_engine.source_adapters.contracts import SourceAdapterError

ORIGIN = "https://www.nbs.rs"
PATH = "/sr_RS/drugi-nivo-navigacije/pres/arhiva-vesti/"
ARCHIVE = ORIGIN + PATH
_ARTICLE = "/sr_RS/scripts/showcontent/index.html"
_DATE = re.compile(r"\b[0-9]{2}\.[0-9]{2}\.[0-9]{4}\.")
type Attrs = list[tuple[str, str | None]]


@dataclass(frozen=True)
class Entry:
    url: str
    title: str
    day: date


def _date(value: str) -> date:
    match = _DATE.search(value)
    if match:
        try:
            return datetime.strptime(match[0], "%d.%m.%Y.").date()
        except ValueError:
            pass
    raise SourceAdapterError("В архиве НБС отсутствует дата публикации")


def _original(href: str) -> str | None:
    try:
        url = urlsplit(urljoin(ARCHIVE, href))
    except ValueError:
        return None
    if url.scheme != "https" or url.netloc not in ("www.nbs.rs", "nbs.rs"):
        return None
    if url.path == _ARTICLE and re.fullmatch(r"id=[1-9][0-9]{0,15}", url.query):
        return ORIGIN + _ARTICLE + "?" + url.query
    if re.fullmatch(r"/documents/(?:[\w-]+/)*[\w.-]+\.pdf", url.path, re.I | re.ASCII):
        return ORIGIN + url.path
    return None


def _clean(parts: list[str]) -> str:
    return " ".join("".join(parts).split())


class ArchivePage(HTMLParser):
    def __init__(self, number: int) -> None:
        super().__init__()
        self.number = number
        self.entries: list[Entry] = []
        self.next_url: str | None = None
        self._pagination = False
        self._table = False
        self._row = False
        self._link: str | None = None
        self._caption = False
        self._title: list[str] = []
        self._parts: list[str] = []

    def _page(self, href: str) -> None:
        # Не передаём идентификатор сессии из ссылки и не переходим на чужой сайт.
        if href.split(";", 1)[0].split("?", 1)[0] != PATH + "index.html":
            return
        for key, value in parse_qsl(href.partition("?")[2]):
            if re.fullmatch("d-[0-9]{1,12}-p", key) and value == str(self.number + 1):
                self.next_url = ARCHIVE + f"index.html?konverzija=no&lang=sr_RS&{key}={value}"

    def handle_starttag(self, tag: str, attrs: Attrs) -> None:
        fields = dict(attrs)
        if tag == "ul" and "pagination" in (fields.get("class") or "").split():
            self._pagination = True
        if tag == "a" and self._pagination:
            self._page(fields.get("href") or "")
        if tag == "table" and fields.get("id") == "news":
            self._table = True
        if not self._table:
            return
        if tag == "tr":
            self._row = True
            self._link = None
            self._parts.clear()
            self._title.clear()
        if self._row and tag in {"a", "form"} and self._link is None:
            self._link = _original(fields.get("action" if tag == "form" else "href") or "")
        if tag in {"button", "a"} and self._link and not self._title:
            self._caption = True

    def handle_data(self, data: str) -> None:
        if self._row:
            self._parts.append(data)
            if self._caption:
                self._title.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "ul":
            self._pagination = False
        if tag in {"button", "a"}:
            self._caption = False
        if tag == "tr" and self._row:
            self._row = False
            if self._link and (title := _clean(self._title)):
                _, label, stamp = _clean(self._parts).rpartition("Датум")
                if not label:
                    raise SourceAdapterError("НБС не указал дату в строке архива")
                self.entries.append(Entry(self._link, title[:300], _date(stamp)))
        if tag == "table":
            self._table = False


class ArticlePage(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._depth = 0
        self._skip = False
        self._date: list[str] = []
        self._title: list[str] = []
        self._body: list[str] = []
        self._parts = self._date

    def handle_starttag(self, tag: str, attrs: Attrs) -> None:
        if tag == "div" and (self._depth or dict(attrs).get("id") == "list_sec"):
            self._depth += 1
        if not self._depth:
            return
        if tag in {"script", "style", "noscript"}:
            self._skip = True
        if tag == "h3":
            self._parts = self._title
        if tag in {"p", "br", "li", "td", "div"}:
            self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if not self._depth:
            return
        if tag == "h3":
            self._parts = self._body
        if tag in {"script", "style", "noscript"}:
            self._skip = False
        if tag == "div":
            self._depth -= 1

    def handle_data(self, data: str) -> None:
        if self._depth and not self._skip:
            self._parts.append(data)

    def original(self, day: date) -> tuple[str, str]:
        title, body = _clean(self._title), _clean(self._body)
        if not title or not body or _date(_clean(self._date)) != day:
            raise SourceAdapterError("Не удалось проверить оригинал НБС")
        return title[:300], body[:100_000]
