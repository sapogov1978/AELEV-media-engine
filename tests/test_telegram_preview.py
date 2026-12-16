from collections.abc import Mapping
from datetime import UTC, datetime

import pytest

from aelev_media_engine.source_adapters.contracts import (
    AdapterResponse,
    SourceAdapterError,
    SourcePreview,
    SourceRateLimited,
    SourceUnavailable,
)
from aelev_media_engine.source_adapters.telegram.source_preview import read_telegram_preview

_URL = "https://t.me/s/mql5ru"
_DATE = "2026-12-02T09:00:00+00:00"


class _Fetch:
    def __init__(self, *responses: AdapterResponse) -> None:
        self._responses = iter(responses)
        self.requests: list[str] = []

    async def __call__(
        self, url: str, *, headers: Mapping[str, str], max_bytes: int
    ) -> AdapterResponse:
        self.requests.append(url)
        assert headers["Accept"] == "text/html"
        assert max_bytes <= 1024 * 1024
        return next(self._responses)


def _response(
    html: str, *, url: str = _URL, status: int = 200, headers: Mapping[str, str] | None = None
) -> AdapterResponse:
    return AdapterResponse(status, headers or {}, html.encode(), url)


def _page(
    *ids: int,
    before: int | None = None,
    older: int | None = None,
    date: str = _DATE,
    views: int = 1,
) -> AdapterResponse:
    cards = "".join(
        f"""
        <div class="tgme_widget_message js-widget_message" data-post="mql5ru/{number}">
          <div><a href="https://outside.example">Автор и текст публикации</a></div>
          <span>{views} views</span>
          <a class="tgme_widget_message_date" href="https://t.me/mql5ru/{number}">
            <time datetime="{date}">09:00</time>
          </a>
        </div>
        """
        for number in ids
    )
    next_page = (
        f'<a class="tme_messages_more" href="/s/mql5ru?before={older}" data-before="{older}"></a>'
        if older is not None
        else ""
    )
    return _response(
        '<meta property="og:title" content="MQL5 Алготрейдинг">'
        '<meta property="og:description" content="Торговые системы &amp; исследования">'
        '<link rel="canonical" href="/s/mql5ru?before=123">'
        '<section class="tgme_channel_history js-message_history">'
        f"{next_page}{cards}</section>",
        url=f"{_URL}?before={before}" if before is not None else _URL,
    )


async def test_initial_preview_and_repeat_keep_metadata_only_and_a_stable_revision() -> None:
    fetch = _Fetch(_page(100, 101, older=100), _page(100, 101, older=100, views=9))
    first = await read_telegram_preview(fetch, "MQL5RU")
    repeated = await read_telegram_preview(fetch, "mql5ru")
    assert first == repeated and first.initial_complete and first.advance_cursor
    assert first.preview == SourcePreview(
        "MQL5 Алготрейдинг",
        "Торговые системы & исследования",
        "https://t.me/mql5ru/101",
        datetime.fromisoformat(_DATE),
    )
    assert [record.external_id for record in first.records] == ["@mql5ru:100", "@mql5ru:101"]
    assert [record.url for record in first.records] == [
        "https://t.me/mql5ru/100",
        "https://t.me/mql5ru/101",
    ]
    assert all(
        record.published_at == datetime.fromisoformat(_DATE)
        and record.title is None
        and record.text is None
        and not record.deleted
        for record in first.records
    )
    resume = _Fetch(_page(100, 101, older=100, views=100))
    result = await read_telegram_preview(resume, "mql5ru", cursor=first.next_cursor)
    assert result.records == () and result.next_cursor == first.next_cursor
    assert fetch.requests + resume.requests == [_URL, _URL, _URL]


async def test_preview_resumes_after_a_gap_and_an_anchor_was_removed() -> None:
    initial = await read_telegram_preview(_Fetch(_page(100, 101, 102)), "mql5ru")
    fetch = _Fetch(
        _page(107, 108, older=107),
        _page(105, 106, before=107, older=105),
        _page(101, 103, 104, before=105, older=101),
    )
    batch = await read_telegram_preview(fetch, "mql5ru", cursor=initial.next_cursor)
    assert [record.external_id for record in batch.records] == [
        f"@mql5ru:{number}" for number in range(103, 109)
    ]
    assert batch.advance_cursor and not batch.initial_complete
    assert fetch.requests == [_URL, f"{_URL}?before=107", f"{_URL}?before=105"]


async def test_preview_does_not_advance_on_an_unmatched_or_mutated_anchor() -> None:
    initial = await read_telegram_preview(_Fetch(_page(100, 101)), "mql5ru")
    changed_date = _page(100, 101, 105, date="2026-12-02T10:00:00+00:00")
    with pytest.raises(SourceAdapterError, match="не совпадает с историей"):
        await read_telegram_preview(_Fetch(changed_date), "mql5ru", cursor=initial.next_cursor)
    with pytest.raises(SourceAdapterError, match="не вернул сохранённую историю"):
        await read_telegram_preview(_Fetch(_page(200, 201)), "mql5ru", cursor=initial.next_cursor)


async def test_preview_limits_older_pages_without_claiming_a_successful_read() -> None:
    initial = await read_telegram_preview(_Fetch(_page(1, 2)), "mql5ru")
    fetch = _Fetch(
        _page(400, older=400),
        _page(300, before=400, older=300),
        _page(200, before=300, older=200),
        _page(100, before=200, older=100),
    )
    with pytest.raises(SourceAdapterError, match="за ограниченный опрос"):
        await read_telegram_preview(fetch, "mql5ru", cursor=initial.next_cursor)
    assert fetch.requests == [
        _URL,
        f"{_URL}?before=400",
        f"{_URL}?before=300",
        f"{_URL}?before=200",
    ]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('data-post="mql5ru/100"', 'data-post="other/100"'),
        ('href="/s/mql5ru?before=123"', 'href="/s/another?before=123"'),
        ('href="https://t.me/mql5ru/100"', 'href="https://t.me/mql5ru/99"'),
        ('href="/s/mql5ru?before=100"', 'href="https://outside.example/s/mql5ru?before=100"'),
        ('href="/s/mql5ru?before=100"', 'href="/s/other?before=100"'),
        (_DATE, "2026-12-02T09:00:00"),
    ],
)
async def test_preview_rejects_invalid_page_and_never_follows_its_links(old: str, new: str) -> None:
    html = _page(100, older=100).body.decode().replace(old, new)
    fetch = _Fetch(_response(html))
    with pytest.raises(SourceAdapterError) as caught:
        await read_telegram_preview(fetch, "mql5ru")
    assert not isinstance(caught.value, SourceUnavailable)
    assert fetch.requests == [_URL]


async def test_preview_malformed_page_is_distinct_from_confirmed_unavailable_source() -> None:
    stub = '<div class="tgme_page"><div class="tgme_page_action">Открыть</div></div>'
    with pytest.raises(SourceUnavailable):
        await read_telegram_preview(_Fetch(_response(stub, url="https://t.me/mql5ru")), "mql5ru")
    for status in (401, 403, 404, 410):
        with pytest.raises(SourceUnavailable):
            await read_telegram_preview(_Fetch(_response("", status=status)), "mql5ru")

    with pytest.raises(SourceAdapterError) as caught:
        await read_telegram_preview(
            _Fetch(_response("<article>unexpected</article>", url="https://t.me/mql5ru")),
            "mql5ru",
        )
    assert not isinstance(caught.value, SourceUnavailable)


async def test_preview_keeps_source_available_when_only_an_older_page_fails() -> None:
    initial = await read_telegram_preview(_Fetch(_page(100, 101)), "mql5ru")
    fetch = _Fetch(
        _page(200, older=200),
        _response("", status=404, url=f"{_URL}?before=200"),
    )
    with pytest.raises(SourceAdapterError, match="не вернул предыдущую страницу") as caught:
        await read_telegram_preview(fetch, "mql5ru", cursor=initial.next_cursor)
    assert not isinstance(caught.value, SourceUnavailable)
    assert fetch.requests == [_URL, f"{_URL}?before=200"]


async def test_preview_rejects_a_cursor_from_another_username_before_fetching() -> None:
    initial = await read_telegram_preview(_Fetch(_page(100)), "mql5ru")
    fetch = _Fetch()
    with pytest.raises(SourceAdapterError, match="курсор"):
        await read_telegram_preview(fetch, "otherchan", cursor=initial.next_cursor)
    assert fetch.requests == []


@pytest.mark.parametrize("value", ["180", "Wed, 01 Jan 2098 00:00:00 GMT"])
async def test_preview_respects_retry_after(value: str) -> None:
    fetch = _Fetch(_response("", status=429, headers={"Retry-After": value}))
    now = datetime.now(UTC)
    with pytest.raises(SourceRateLimited) as raised:
        await read_telegram_preview(fetch, "mql5ru")
    retry_at = raised.value.retry_at
    assert retry_at is not None and retry_at >= now
    if value == "180":
        assert 180 <= (retry_at - now).total_seconds() < 181
    else:
        assert retry_at == datetime(2098, 1, 1, tzinfo=UTC)


async def test_preview_collects_only_the_permitted_message_text_or_caption() -> None:
    page = _page(100, 101, 102)
    html = (
        page.body.decode()
        .replace(
            "<span>1 views</span>",
            '<div class="tgme_widget_message_text js-message_text">Книга &amp; '
            '<b>метод</b><br/>См. <a href="https://example.org">отчёт</a>'
            "<script>secret()</script></div>",
            1,
        )
        .replace("<span>1 views</span>", '<div class="tgme_widget_message_text">Подпись</div>', 1)
    )
    plain = await read_telegram_preview(_Fetch(_response(html)), "mql5ru")
    assert all(r.text is None and r.title is None for r in plain.records)
    records = await read_telegram_preview(_Fetch(_response(html)), "mql5ru", include_content=True)
    assert [r.text for r in records.records] == [
        "Книга & метод\nСм. отчёт\nhttps://example.org",
        "Подпись",
        None,
    ]
    restored = await read_telegram_preview(
        _Fetch(_response(html)), "mql5ru", include_content=True, cursor=plain.next_cursor
    )
    assert restored.records == records.records
    assert restored.next_cursor == records.next_cursor != plain.next_cursor
    assert not restored.initial_complete
    assert plain.records[0].revision != records.records[0].revision
    replay = await read_telegram_preview(
        _Fetch(_response(html)), "mql5ru", include_content=True, cursor=records.next_cursor
    )
    assert not replay.records


async def test_mixed_case_post_link_preserves_verified_channel_identity() -> None:
    body = _page(89, older=89).body.decode().replace("mql5ru", "Mql5RU")
    batch = await read_telegram_preview(_Fetch(_response(body)), "mql5ru", include_content=True)
    assert batch.records[0].url == "https://t.me/mql5ru/89"
