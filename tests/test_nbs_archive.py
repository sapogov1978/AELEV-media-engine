import asyncio
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from io import BytesIO
from zoneinfo import ZoneInfo

import pytest
from conftest import editor_principal
from httpx import AsyncClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_editorial_selection import selection_client as selection_client
from test_openai_runtime import _tick
from test_security_api import csrf

from aelev_media_engine import source_sync
from aelev_media_engine.ai.runtime import build_configured_job_handlers
from aelev_media_engine.editorial.selection import SELECTION_KIND
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.scheduling import schedule_for
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalResponse
from aelev_media_engine.source_adapters.contracts import (
    SourceAdapterError,
    SourceRateLimited,
    revision_digest,
)
from aelev_media_engine.source_adapters.feeds.nbs import find_address, read_archive
from aelev_media_engine.source_adapters.feeds.nbs_markup import ARCHIVE, ORIGIN, PATH
from aelev_media_engine.sources.schemas import SourceDraft
from aelev_media_engine.sources.service import get_source, register_external_source
from aelev_media_engine.worker import run_batch

_FEED = (
    "https://nbs.rs/system/modules/yu.nbs.news/elements/responsive/RSSnews.xml"
    "?kategorija=158&lang=sr_RS&konverzija=no"
)
_SOURCE_API = "/api/v1/sources/external"
_ITEM = "/sr_RS/scripts/showcontent/index.html?id="
_PDF = "/documents/example/report.pdf"
_SINCE = datetime(2025, 7, 1, 22, 15, tzinfo=UTC)


def _archive(*links: tuple[str, str], more: bool = False) -> bytes:
    rows = []
    for address, day in links:
        button = (
            f'<a href="{address}">Report</a>'
            if address.endswith(".pdf")
            else f'<form method="post" action="{address}"><button>News</button></form>'
        )
        rows.append(f"<tr><td>{button}<p>Short excerpt</p>Датум : {day}.</td></tr>")
    page = '<table id="news">' + "".join(rows) + "</table>"
    if more:
        page += (
            f'<ul class="pagination"><li><a href="{PATH}index.html;jsessionid=DROP'
            '?lang=sr_RS&amp;d-295-p=2">2</a></li></ul>'
        )
    return page.encode()


def _article(day: str, content: str) -> bytes:
    return (
        f'<header>Navigation</header><div id="list_sec"><i>{day}.</i>'
        f"<h3>Article</h3><p>{content}</p><script>Skip</script></div>Footer"
    ).encode()


def _document() -> bytes:
    document = PdfWriter()
    page = document.add_blank_page(width=200, height=200)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 20 80 Td (Original report) Tj ET")
    page[NameObject("/Contents")] = stream
    result = BytesIO()
    document.write(result)
    return result.getvalue()


def _serve(monkeypatch: pytest.MonkeyPatch, pages: dict[str, bytes]) -> list[str]:
    calls: list[str] = []

    async def request(scope: CredentialScope, url: str, **kwargs: object) -> ExternalResponse:
        assert scope.provider == "rss" and kwargs["allowed_origins"] == (ORIGIN,)
        calls.append(url)
        is_pdf = url.endswith(".pdf")
        mime = "application/pdf" if is_pdf else "text/html"
        types = kwargs["allowed_content_types"]
        assert isinstance(types, Collection) and mime in types
        target = ORIGIN + "/export/sites/NBS_site" + _PDF if is_pdf else url
        return ExternalResponse(200, mime, {}, pages[url], target)

    monkeypatch.setattr(source_sync, "request_external", request)
    return calls


def test_nbs_only_matches_the_public_all_news_feed() -> None:
    draft = find_address(_FEED)
    assert (
        draft and draft.url == ARCHIVE and draft.external_id == "sha256:" + revision_digest(_FEED)
    )
    assert find_address(ARCHIVE) == find_address(ARCHIVE.replace("/sr_RS/", "/sr/")) == draft
    assert find_address(_FEED.replace("158", "238")) is None
    assert find_address(_FEED.replace("nbs.rs", "nbs.rs.example")) is None
    assert find_address(_FEED + "&lang=en") is None


async def test_pages_calendar_day_trusted_originals_and_pdf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = "02.07.2025"
    first = _ITEM + "11"
    second = ARCHIVE + "index.html?konverzija=no&lang=sr_RS&d-295-p=2"
    calls = _serve(
        monkeypatch,
        {
            ARCHIVE: _archive(
                (first, day), ("https://elsewhere.example/", "02.07.2025"), more=True
            ),
            second: _archive((first, day), (_PDF, day), (_ITEM + "2", "01.07.2025"), more=True),
            ORIGIN + first: _article(day, "Full <em>text</em>"),
            ORIGIN + _PDF: _document(),
        },
    )
    batch = await read_archive(source_sync._transport(), "acct", _SINCE, None, store=True)
    assert {record.text for record in batch.records} == {"Full text", "Original report"}
    assert {record.url for record in batch.records} == {ORIGIN + first, ORIGIN + _PDF}
    assert batch.records[0].published_at == _SINCE - timedelta(minutes=15)
    assert batch.advance_cursor and batch.next_cursor == "nbs:2025-07-02"
    assert sorted(calls) == sorted([ARCHIVE, second, ORIGIN + first, ORIGIN + _PDF])


async def test_unavailable_original_does_not_hide_others_or_advance_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = "03.07.2025"
    pages = {
        ARCHIVE: _archive((_ITEM + "51", day), (_PDF, day)),
        ORIGIN + _ITEM + "51": _article(day, "Complete"),
        ORIGIN + _PDF: b"<html>Blocked</html>",
    }
    _serve(monkeypatch, pages)
    cursor = "nbs:2025-07-02"
    batch = await read_archive(source_sync._transport(), "acct", _SINCE, cursor, store=True)
    assert not batch.advance_cursor and batch.next_cursor == cursor
    assert [entry.text for entry in batch.records] == ["Complete"]
    pages[ORIGIN + _ITEM + "51"] = _article("02.07.2025", "Wrong date")
    with pytest.raises(SourceAdapterError):
        await read_archive(source_sync._transport(), "acct", _SINCE, cursor, store=True)
    pages[ARCHIVE] = b"<html><title>Pristup je blokiran!</title></html>"
    with pytest.raises(SourceAdapterError):
        await read_archive(source_sync._transport(), "acct", _SINCE, cursor, store=True)


@pytest.mark.postgres
@pytest.mark.usefixtures("daily_backup_done")
async def test_registered_feed_and_archive_share_one_inbox_without_ai(
    selection_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = selection_client
    now = utc_now()
    local = now.astimezone(ZoneInfo("Europe/Belgrade"))
    day = local.strftime("%d.%m.%Y")
    yesterday = (local - timedelta(days=1)).strftime("%d.%m.%Y")
    calls = _serve(
        monkeypatch,
        {
            ARCHIVE: _archive((_ITEM + "91", day), (_ITEM + "80", yesterday)),
            ORIGIN + _ITEM + "91": _article(day, "Complete article"),
        },
    )

    async def unexpected(url: str) -> None:
        raise AssertionError("Оригинал уже загружен")

    monkeypatch.setattr("aelev_media_engine.editorial.selection.resolve_public_article", unexpected)
    editor = await editor_principal(c, database_sessions)
    async with database_sessions.begin() as session:
        source = await register_external_source(
            session,
            SourceDraft(
                adapter="rss",
                url=_FEED,
                external_id="sha256:" + revision_digest(_FEED),
                display_name="nbs.rs",
            ),
            editor,
            publicly_readable=True,
        )
        source.created_at = now
        sid, version = source.id, source.policy_version
    for method, path in [("POST", _SOURCE_API), ("PATCH", f"{_SOURCE_API}/{sid}")]:
        repeat = await c.request(method, path, headers=csrf(c), json={"url": ARCHIVE})
        assert repeat.status_code in (200, 201) and repeat.json()["id"] == str(sid)
        assert repeat.json()["enabled"]
    assert len((await c.get(_SOURCE_API)).json()) == 1
    assert (await _tick(c))["succeeded"] == 2
    handlers = {SELECTION_KIND: build_configured_job_handlers(database_sessions)[SELECTION_KIND]}
    result = await run_batch(database_sessions, handlers, schedule_due=schedule_for(handlers))
    assert result.succeeded == 1
    [row] = (await c.get("/api/v1/content/inbox?kind=external")).json()
    assert row["original_text"] == "Complete article" and row["candidate_status"] == "pending"
    assert row["published_day"] == local.date().isoformat() and row["article_text"] is None
    assert _FEED not in calls and calls.count(ORIGIN + _ITEM + "91") == 1
    async with database_sessions.begin() as session:
        source = await get_source(session, sid)
        assert (source.url, source.created_at, source.policy_version) == (_FEED, now, version)
        assert source.observation_number == 1
        assert not await session.scalar(
            select(Job.id).where(
                Job.kind.in_(
                    (
                        "editorial.external_preparation",
                        "editorial.translate",
                        "editorial.fact_check",
                    )
                )
            )
        )


async def test_date_in_headline_does_not_replace_missing_archive_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = _archive((_ITEM + "1", "02.07.2025")).replace("Датум".encode(), b"")
    _serve(monkeypatch, {ARCHIVE: body.replace(b"News", b"News 02.07.2025.")})
    with pytest.raises(SourceAdapterError, match="дату"):
        await read_archive(source_sync._transport(), "acct", _SINCE, None, store=True)


async def test_rate_limit_cancels_other_archive_downloads(monkeypatch: pytest.MonkeyPatch) -> None:
    started, stopped = asyncio.Event(), asyncio.Event()

    async def request(scope: CredentialScope, url: str, **kwargs: object) -> ExternalResponse:
        if url == ARCHIVE:
            page = _archive((_ITEM + "1", "02.07.2025"), (_ITEM + "2", "02.07.2025"))
            return ExternalResponse(200, "text/html", {}, page, url)
        if url.endswith("id=2"):
            await started.wait()
            return ExternalResponse(429, "text/html", {}, b"", url)
        started.set()
        try:
            await asyncio.sleep(5)
        finally:
            stopped.set()
        raise AssertionError("Загрузка продолжилась после ответа 429")

    monkeypatch.setattr(source_sync, "request_external", request)
    with pytest.raises(SourceRateLimited):
        async with asyncio.timeout(2):
            await read_archive(source_sync._transport(), "acct", _SINCE, None, store=True)
    assert stopped.is_set()
