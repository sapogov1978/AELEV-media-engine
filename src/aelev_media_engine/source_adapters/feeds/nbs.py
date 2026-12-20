"""Публичный архив НБС заменяет только сербскую ленту всех новостей."""

import asyncio
import sys
from datetime import UTC, date, datetime, time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

from aelev_media_engine.security.egress import ExternalRequestError
from aelev_media_engine.source_adapters.contracts import (
    Fetch,
    SourceAdapterError,
    SourceBatch,
    SourcePreview,
    SourceRateLimited,
    SourceRecord,
    checked_body,
    revision_digest,
    text_value,
)
from aelev_media_engine.source_adapters.feeds.nbs_markup import (
    ARCHIVE,
    ORIGIN,
    PATH,
    ArchivePage,
    ArticlePage,
    Entry,
)
from aelev_media_engine.source_adapters.runtime import SourceTransport
from aelev_media_engine.sources.schemas import SourceDraft

_ZONE = ZoneInfo("Europe/Belgrade")
_RSS_PATH = "/system/modules/yu.nbs.news/elements/responsive/RSSnews.xml"
_PARAMS = "kategorija=158&lang=sr_RS&konverzija=no"
_FEED = f"https://nbs.rs{_RSS_PATH}?{_PARAMS}"
ARCHIVE_ID = "sha256:" + revision_digest(_FEED)
TIMEZONE = _ZONE.key
_HTML = ("text/html", "application/xhtml+xml")
_MAX_PDF = 8 * 1024 * 1024
_MAX_PAGE = 1024 * 1024
_NAME = "Народна банка Србије"


def find_address(url: str) -> SourceDraft | None:
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in {"www.nbs.rs", "nbs.rs"}:
        return None
    archive = parts.path in {PATH, PATH + "index.html", PATH.replace("/sr_RS/", "/sr/")}
    if not (
        (archive and not parts.query)
        or (
            parts.path == _RSS_PATH
            and sorted(parse_qsl(parts.query, keep_blank_values=True)) == sorted(parse_qsl(_PARAMS))
        )
    ):
        return None
    # Сохраняем идентификатор ранее подключённой ленты.
    return SourceDraft(
        adapter="rss",
        external_id=ARCHIVE_ID,
        url=ARCHIVE,
        display_name=_NAME,
    )


async def _html(fetch: Fetch, url: str, parser: ArchivePage | ArticlePage) -> None:
    response = await fetch(url, headers={"Accept": ", ".join(_HTML)}, max_bytes=_MAX_PAGE)
    body = checked_body(response, max_bytes=_MAX_PAGE)
    if response.url != url:
        raise SourceAdapterError("НБС изменил адрес страницы")
    try:
        parser.feed(body.decode("utf-8-sig"))
        parser.close()
    except (UnicodeError, AssertionError) as exc:
        raise SourceAdapterError("Не удалось разобрать страницу НБС") from exc


async def _index(fetch: Fetch, url: str, number: int) -> ArchivePage:
    page = ArchivePage(number)
    await _html(fetch, url, page)
    if not page.entries:
        raise SourceAdapterError("В архиве НБС не найдены ссылки на публикации")
    return page


async def preview(source: SourceDraft, transport: SourceTransport) -> SourcePreview:
    fetch = transport.fetch_for("rss", source.external_id, ORIGIN, _HTML)
    first = (await _index(fetch, ARCHIVE, 1)).entries[0]
    return SourcePreview(title=_NAME, description=first.title, latest_post_url=first.url)


async def _pdf(fetch: Fetch, url: str) -> str:
    response = await fetch(url, headers={"Accept": "application/pdf"}, max_bytes=_MAX_PDF)
    body = checked_body(response, max_bytes=_MAX_PDF)
    exported = url.replace(ORIGIN + "/", ORIGIN + "/export/sites/NBS_site/", 1)
    if response.url not in {url, exported} or not body.startswith(b"%PDF-"):
        raise SourceAdapterError("НБС не вернул исходный PDF")
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(Path(__file__).with_name("pdf_text.py")),
        env={},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(6):
            output, _ = await process.communicate(body)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    text = text_value(output.decode(), max_length=100_000)
    if process.returncode or not text:
        raise SourceAdapterError("Нет доступного текста в PDF НБС")
    return text


async def read_archive(
    transport: SourceTransport, account: str, since: datetime, cursor: str | None, *, store: bool
) -> SourceBatch:
    fetch = transport.fetch_for("rss", account, ORIGIN, _HTML)
    pdf = transport.fetch_for("rss", account, ORIGIN, ("application/pdf",))
    start = since.astimezone(_ZONE).date()
    if cursor and cursor.startswith("nbs:"):
        start = max(start, date.fromisoformat(cursor[4:]))
    today = transport.clock().astimezone(_ZONE).date()
    url = ARCHIVE
    entries: dict[str, Entry] = {}
    for number in range(1, 21):
        page = await _index(fetch, url, number)
        for entry in page.entries:
            if start <= entry.day <= today:
                entries.setdefault(entry.url, entry)
        if not page.next_url or min(item.day for item in page.entries) < start:
            break
        url = page.next_url
    else:
        raise SourceAdapterError("Превышен предел страниц архива НБС")

    slots = asyncio.Semaphore(3)
    pdf_slot = asyncio.Lock()

    async def original(item: Entry) -> SourceRecord | None:
        title, text = item.title, None
        try:
            async with slots:
                if store:
                    if item.url.lower().endswith(".pdf"):
                        async with pdf_slot:
                            text = await _pdf(pdf, item.url)
                    else:
                        article = ArticlePage()
                        await _html(fetch, item.url, article)
                        title, text = article.original(item.day)
        except SourceRateLimited:
            raise
        except (SourceAdapterError, ExternalRequestError, TimeoutError):
            # Недоступность отдельного документа не означает отзыв доступа к архиву.
            return None
        midnight = datetime.combine(item.day, time.min, _ZONE).astimezone(UTC)
        return SourceRecord(
            "nbs:" + revision_digest(item.url),
            revision_digest(item.url, item.day.isoformat(), title, text),
            item.url,
            midnight,
            title if store else None,
            text,
        )

    items = sorted(entries.values(), key=lambda item: item.day)
    tasks = [asyncio.create_task(original(item)) for item in items]
    try:
        results = await asyncio.gather(*tasks)
    finally:
        # При ограничении частоты запросов не оставляем загрузки в фоне.
        unfinished = [task for task in tasks if not task.done()]
        for task in unfinished:
            task.cancel()
        if unfinished:
            await asyncio.gather(*unfinished, return_exceptions=True)
    records = tuple(record for record in results if record is not None)
    if len(records) != len(items):
        if not records:
            raise SourceAdapterError("Не удалось прочитать оригиналы из архива НБС")
        return SourceBatch(records, cursor)
    latest = items[-1].day if items else start
    return SourceBatch(records, "nbs:" + latest.isoformat(), advance_cursor=True)
