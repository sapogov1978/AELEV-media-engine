import re
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from aelev_media_engine.source_adapters.contracts import (
    AdapterResponse,
    Fetch,
    SourceAdapterError,
    SourceBatch,
    SourcePreview,
    SourceRateLimited,
    SourceRecord,
    SourceUnavailable,
    checked_body,
    https_url,
    revision_digest,
)
from aelev_media_engine.source_adapters.markup import published_time
from aelev_media_engine.source_adapters.telegram.address import (
    TELEGRAM_PUBLIC_ORIGIN,
    telegram_channel_address,
)

_MAX_PAGE_BYTES = 512 * 1024
_MAX_PAGES = 4
_ANCHORS = 8
_POST_NUMBER = re.compile(r"[1-9][0-9]{0,9}\Z")
_IGNORED = {"script", "style", "template", "noscript"}


def _brief(value: str | None, limit: int) -> str | None:
    clean = " ".join((value or "").replace("\x00", "").split())
    if len(clean) > limit:
        clean = clean[: limit - 1].rstrip() + "…"
    return clean or None


def _post_id(value: str) -> int:
    if not _POST_NUMBER.fullmatch(value) or int(value) >= 2**31:
        raise SourceAdapterError("Некорректный ID публикации Telegram")
    return int(value)


def _preview_url(username: str, before: int | None = None) -> str:
    base = f"{TELEGRAM_PUBLIC_ORIGIN}/s/{username}"
    return base if before is None else f"{base}?before={before}"


def _post_url(username: str, post_id: int) -> str:
    return f"{TELEGRAM_PUBLIC_ORIGIN}/{username}/{post_id}"


class _Preview(HTMLParser):
    def __init__(self, username: str, *, include_content: bool) -> None:
        super().__init__(convert_charrefs=True)
        self.username = username
        self.canonical = ""
        self.title: str | None = None
        self.description: str | None = None
        self.before: int | None = None
        self.posts: dict[int, datetime] = {}
        self.include_content = include_content
        self.texts: dict[int, str] = {}
        self._text_depth = 0
        self._parts: list[str] = []
        self._links: dict[str, None] = {}
        self.stub = False
        self._saw_stub_page = False
        self._history = False
        self._ignored: list[str] = []
        self._card_depth = 0
        self._post: int | None = None
        self._time: datetime | None = None
        self._date_link = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _IGNORED:
            self._ignored.append(tag)
        if self._ignored:
            return
        fields = dict(attrs)
        classes = (fields.get("class") or "").split()
        if tag == "link" and fields.get("rel") == "canonical":
            self.canonical = fields.get("href") or ""
        if tag == "meta" and not self._history:
            if fields.get("property") == "og:title":
                self.title = _brief(fields.get("content"), 300)
            if fields.get("property") == "og:description":
                self.description = _brief(fields.get("content"), 360)
        if "tgme_page" in classes:
            self._saw_stub_page = True
        if "tgme_page_action" in classes and self._saw_stub_page:
            self.stub = True
        if tag == "section" and "tgme_channel_history" in classes:
            self._history = True
        if not self._history:
            return
        if tag == "div":
            self._start_div(classes, fields.get("data-post"))
        if tag == "a" and "tme_messages_more" in classes and "data-before" in fields:
            before = _post_id(fields.get("data-before") or "")
            previous = urljoin(TELEGRAM_PUBLIC_ORIGIN, fields.get("href") or "")
            if (
                self.before is not None
                or not previous.isascii()
                or previous.lower() != _preview_url(self.username, before)
            ):
                raise SourceAdapterError("Некорректная ссылка на предыдущую страницу Telegram")
            self.before = before
        if self._post is None:
            return
        if self._text_depth and tag == "a" and self.include_content:
            try:
                target = https_url(fields.get("href") or "")
                if urlsplit(target).hostname not in {"t.me", "telegram.me"}:
                    self._links[target] = None
            except SourceAdapterError:
                pass
        if self._text_depth and tag == "br":
            self._parts.append("\n")
        if tag == "a" and "tgme_widget_message_date" in classes:
            # Регистр имени канала не влияет на то, какому сообщению принадлежит дата.
            expected = _post_url(self.username, self._post)
            link = fields.get("href") or ""
            if not link.isascii() or link.lower() != expected:
                raise SourceAdapterError("Дата Telegram относится к другому посту")
            self._date_link = True
        if tag == "time" and self._date_link:
            if self._time is not None:
                raise SourceAdapterError("Повторная дата публикации Telegram")
            self._time = published_time(fields.get("datetime"))
            if self._time is None:
                raise SourceAdapterError("Некорректная дата публикации Telegram")

    def _start_div(self, classes: list[str], data_post: str | None) -> None:
        if "tgme_widget_message" in classes:
            username, separator, identifier = (data_post or "").partition("/")
            if (
                not separator
                or not username.isascii()
                or username.lower() != self.username
                or self._post is not None
            ):
                raise SourceAdapterError("Карточка Telegram не соответствует каналу")
            self._post = _post_id(identifier)
            self._time = None
        elif self._post is not None and data_post:
            raise SourceAdapterError("Вложенная карточка Telegram")
        if self._post is not None:
            self._card_depth += 1
            if (
                self.include_content
                and "tgme_widget_message_text" in classes
                and not self._text_depth
            ):
                self._text_depth = self._card_depth
                if self._parts:
                    self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._text_depth and not self._ignored:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._ignored:
            if tag == self._ignored[-1]:
                self._ignored.pop()
            return
        if tag == "a":
            self._date_link = False
        if tag == "div" and self._card_depth:
            if self._text_depth == self._card_depth:
                self._text_depth = 0
            self._card_depth -= 1
            if self._card_depth == 0:
                if self._post is None or self._time is None or self._post in self.posts:
                    raise SourceAdapterError("Неполная или повторная карточка Telegram")
                self.posts[self._post] = self._time
                text = "".join(self._parts).replace("\x00", "").strip()
                for target in self._links:
                    if target not in text:
                        text = f"{text}\n{target}".strip()
                self._links.clear()
                if text:
                    if len(text) > 100_000:
                        raise SourceAdapterError("Слишком длинный текст публикации Telegram")
                    self.texts[self._post] = text
                self._parts.clear()
                self._post = None
        if tag == "section":
            self._history = False

    def validate(self, final_url: str, before: int | None) -> None:
        requested = _preview_url(self.username, before)
        if (
            final_url in {requested, f"{TELEGRAM_PUBLIC_ORIGIN}/{self.username}"}
            and self.stub
            and not self.posts
            and not self.canonical
        ):
            raise SourceUnavailable("Публичный предпросмотр Telegram недоступен")
        canonical = urlsplit(urljoin(TELEGRAM_PUBLIC_ORIGIN, self.canonical))
        if (
            not final_url.isascii()
            or final_url.lower() != requested
            or not canonical.path.isascii()
            or (canonical.scheme, canonical.netloc, canonical.path.lower())
            != ("https", "t.me", f"/s/{self.username}")
            or not self.posts
            or self._post is not None
            or (self.before is not None and self.before != min(self.posts))
            or (before is not None and max(self.posts) >= before)
        ):
            raise SourceAdapterError("Неподтверждённая страница предпросмотра Telegram")


def _retry_at(response: AdapterResponse) -> datetime | None:
    value = (response.header("retry-after") or "").strip()
    now = datetime.now(UTC)
    try:
        if len(value) <= 9 and value.isascii() and value.isdecimal():
            return now + timedelta(seconds=int(value))
        parsed = parsedate_to_datetime(value)
        return parsed.astimezone(UTC) if parsed.tzinfo is not None and parsed > now else None
    except (ValueError, OverflowError):
        return None


async def _read_page(
    fetch: Fetch, username: str, before: int | None, *, include_content: bool
) -> _Preview:
    response = await fetch(
        _preview_url(username, before), headers={"Accept": "text/html"}, max_bytes=_MAX_PAGE_BYTES
    )
    if response.status_code == 429:
        raise SourceRateLimited(_retry_at(response))
    body = checked_body(response, max_bytes=_MAX_PAGE_BYTES)
    content_type = (response.header("content-type") or "text/html").split(";", 1)[0]
    if content_type.strip().lower() != "text/html":
        raise SourceAdapterError("Ожидается HTML предпросмотра Telegram")
    page = _Preview(username, include_content=include_content)
    try:
        page.feed(body.decode("utf-8-sig"))
        page.close()
        page.validate(response.url, before)
    except SourceAdapterError:
        raise
    except (AssertionError, ValueError) as error:
        raise SourceAdapterError("Некорректная разметка предпросмотра Telegram") from error
    return page


def _cursor_anchors(username: str, cursor: str | None) -> dict[int, datetime]:
    if cursor is None:
        return {}
    try:
        if len(cursor) > 1024:
            raise ValueError
        channel, *items = cursor.split("|", maxsplit=_ANCHORS + 1)
        if channel not in {f"v1:{username}", f"v2:{username}"} or not 1 <= len(items) <= _ANCHORS:
            raise ValueError
        anchors: dict[int, datetime] = {}
        for item in items:
            identifier, separator, stamp = item.partition("=")
            date = published_time(stamp)
            number = _post_id(identifier)
            if not separator or date is None or number in anchors:
                raise ValueError
            anchors[number] = date
        return anchors
    except ValueError as error:
        raise SourceAdapterError("Некорректный курсор предпросмотра Telegram") from error


async def read_telegram_preview(
    fetch: Fetch, username: str, *, cursor: str | None = None, include_content: bool = False
) -> SourceBatch:
    username = username.lower()
    if telegram_channel_address(f"{TELEGRAM_PUBLIC_ORIGIN}/{username}") != username:
        raise SourceAdapterError("Ожидается имя публичного канала Telegram")
    anchors = _cursor_anchors(username, cursor)
    posts: dict[int, datetime] = {}
    texts: dict[int, str] = {}
    preview = None
    before = None
    for _ in range(_MAX_PAGES):
        try:
            page = await _read_page(fetch, username, before, include_content=include_content)
        except SourceUnavailable as error:
            if before is None:
                raise
            raise SourceAdapterError("Telegram не вернул предыдущую страницу канала") from error
        if before is None:
            latest_post = max(page.posts)
            preview = SourcePreview(
                title=page.title,
                description=page.description,
                latest_post_url=_post_url(username, latest_post),
                latest_post_at=page.posts[latest_post],
            )
        common = anchors.keys() & page.posts.keys()
        if any(anchors[number] != page.posts[number] for number in common):
            raise SourceAdapterError("Предпросмотр Telegram не совпадает с историей источника")
        posts.update(page.posts)
        texts.update(page.texts)
        if not anchors or common:
            break
        before = page.before
        if before is None or min(page.posts) < min(anchors):
            raise SourceAdapterError("Telegram не вернул сохранённую историю источника")
    else:
        raise SourceAdapterError("Не найдено пересечение с курсором Telegram за ограниченный опрос")

    records = []
    # Старый курсор фиксировал номера сообщений даже при чтении без текста.
    # Сначала проверяем пересечение по датам, затем один раз читаем доступные тексты.
    reread = include_content and cursor is not None and cursor.startswith("v1:")
    high_water = 0 if reread else max(anchors, default=0)
    for number, date in sorted(posts.items()):
        if number > high_water:
            url = _post_url(username, number)
            text = texts.get(number)
            records.append(
                SourceRecord(
                    external_id=f"@{username}:{number}",
                    revision=revision_digest(url, date.isoformat(), text)
                    if text
                    else revision_digest(url, date.isoformat()),
                    text=text,
                    url=url,
                    published_at=date,
                )
            )
    latest = anchors | posts
    known = sorted(latest, reverse=True)[:_ANCHORS]
    version = "v2" if include_content else "v1"
    next_cursor = "|".join(
        [f"{version}:{username}", *(f"{key}={latest[key].isoformat()}" for key in known)]
    )
    return SourceBatch(
        tuple(records),
        next_cursor,
        advance_cursor=True,
        initial_complete=not anchors,
        preview=preview,
    )
