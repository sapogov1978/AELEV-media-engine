import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import pytest
from conftest import github_repository_html

from aelev_media_engine.source_adapters.contracts import (
    AdapterResponse,
    SourceAdapterError,
    SourceRateLimited,
    SourceUnavailable,
)
from aelev_media_engine.source_adapters.feeds.source import read_feed
from aelev_media_engine.source_adapters.github.source import (
    API_ORIGIN,
    GitHubAdapter,
    GitHubSource,
    GitHubWebReader,
    github_changelog_push,
    github_push_identity,
)
from aelev_media_engine.source_adapters.pages.source import read_web_page
from aelev_media_engine.source_adapters.telegram.source import (
    TelegramBotChannel,
    normalize_telegram_update,
    telegram_channel_id,
)

SHA_A = "a" * 40
SHA_B = "b" * 40
REPO = f"{API_ORIGIN}/repos/example/project"
BRANCH_PAGE = "https://github.com/example/project/tree/refs/heads/release/stable"
RAW_REPO = "https://raw.githubusercontent.com/example/project"
FEED_URL = "https://publisher.example/feed"
PAGE_URL = "https://publisher.example/bulletin"
CHANNEL = TelegramBotChannel(-1001234567890, "publisher_alpha")
SOURCE = GitHubSource("example", "project", "release/stable", "docs/CHANGELOG.md", 15)


class Responses:
    def __init__(self, *responses: AdapterResponse) -> None:
        self._responses = iter(responses)
        self.requests: list[tuple[str, dict[str, str], int]] = []

    async def __call__(
        self, url: str, *, headers: Mapping[str, str], max_bytes: int
    ) -> AdapterResponse:
        self.requests.append((url, dict(headers), max_bytes))
        return next(self._responses)


def _json(value: object, url: str, *, headers: Mapping[str, str] | None = None) -> AdapterResponse:
    return AdapterResponse(200, headers or {}, json.dumps(value).encode(), url)


def _repo(*, private: bool = False, owner: str = "example") -> dict[str, object]:
    return {
        "id": 15,
        "name": "project",
        "owner": {"login": owner},
        "private": private,
        "default_branch": "release/stable",
    }


def _head(sha: str, *, public: bool = True, repository_id: int = 15) -> AdapterResponse:
    return AdapterResponse(
        200,
        {},
        github_repository_html(
            repository_id,
            "example",
            "project",
            "release/stable",
            sha,
            explicit_branch=True,
            public=public,
        ),
        BRANCH_PAGE,
    )


def _file(document: str, sha: str, *, path: str = SOURCE.path) -> AdapterResponse:
    return AdapterResponse(200, {}, document.encode(), f"{RAW_REPO}/{sha}/{path}")


async def test_github_discovery_uses_bounded_public_pagination() -> None:
    endpoint = f"{API_ORIGIN}/users/example/repos"
    numbered_endpoint = f"{API_ORIGIN}/user/583231/repos"
    response = _json(
        [_repo(), _repo(private=True), _repo(owner="another-user")],
        endpoint,
        headers={
            "Link": (
                f'<{numbered_endpoint}?type=owner&per_page=100&page=2>; rel="next", '
                f'<{numbered_endpoint}?type=owner&per_page=100&page=2>; rel="last"'
            )
        },
    )
    fetch = Responses(response)
    page = await GitHubAdapter(fetch).discover("example")

    assert page.next_page == 2
    assert [(item.repository_id, item.url, item.default_branch) for item in page.candidates] == [
        (15, "https://github.com/example/project", "release/stable")
    ]
    url, headers, byte_limit = fetch.requests[0]
    assert url == endpoint + "?type=owner&per_page=100&page=1"
    assert headers == {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2026-03-10",
    }
    assert byte_limit < 3_000_000


async def test_github_discovery_rejects_unrelated_next_page() -> None:
    endpoint = f"{API_ORIGIN}/users/example/repos"
    fetch = Responses(_json([], endpoint, headers={"Link": f'<{REPO}?page=2>; rel="next"'}))
    with pytest.raises(SourceAdapterError, match="следующей страницы"):
        await GitHubAdapter(fetch).discover("example")
    assert len(fetch.requests) == 1


async def test_github_uses_immutable_snapshot_and_preserves_unchanged_entries() -> None:
    text = (
        "# История\n\n"
        "- 2026-11-28 — Независимая запись\n\n"
        "## 2026-11-29\n\n- Первый раздел\n\n"
        "## 2026-11-29\n\n- Второй раздел\n\n"
        "## Unreleased\n\n- Обработка\n"
    )
    fetch = Responses(
        _head(SHA_A),
        _file(text, SHA_A),
        _head(SHA_B),
        _file(text.replace("# История", "# История\n"), SHA_B),
        _head(SHA_B),
    )
    adapter = GitHubWebReader(fetch, fetch)
    first = await adapter.read_changelog(SOURCE, include_content=True)
    second = await adapter.read_changelog(SOURCE, cursor=first.next_cursor, include_content=True)
    unchanged = await adapter.read_changelog(
        SOURCE, cursor=second.next_cursor, include_content=True
    )

    assert first.advance_cursor and first.initial_complete
    assert (first.next_cursor, second.next_cursor, unchanged.next_cursor) == (SHA_A, SHA_B, SHA_B)
    assert not unchanged.records
    assert len(first.records) == 4
    assert len({record.external_id for record in first.records}) == 4
    assert [record.published_at for record in first.records] == [
        datetime(2026, 11, 28, tzinfo=UTC),
        datetime(2026, 11, 29, tzinfo=UTC),
        datetime(2026, 11, 29, tzinfo=UTC),
        None,
    ]
    first_entry = first.records[0]
    assert first_entry.text == "- 2026-11-28 — Независимая запись"
    assert (
        first_entry.url == f"https://github.com/example/project/blob/{SHA_A}/docs/CHANGELOG.md#L3"
    )
    assert first_entry.url != second.records[0].url
    assert [(item.external_id, item.revision) for item in first.records] == [
        (item.external_id, item.revision) for item in second.records
    ]
    assert [request[0] for request in fetch.requests] == [
        BRANCH_PAGE,
        f"{RAW_REPO}/{SHA_A}/docs/CHANGELOG.md",
        BRANCH_PAGE,
        f"{RAW_REPO}/{SHA_B}/docs/CHANGELOG.md",
        BRANCH_PAGE,
    ]


async def test_github_metadata_stays_within_import_contract() -> None:
    text = (
        f"# История\n- 2026-11-28 — {'т' * 450}\n"
        f"## 2026-12-02 — {'з' * 450}\nНовая запись\n"
        "## Unreleased — после 2026-11-19\nбудущая запись\n"
    )
    fetch = Responses(_head(SHA_A), _file(text, SHA_A))
    result = await GitHubWebReader(fetch, fetch).read_changelog(SOURCE)
    first, heading, unreleased = result.records

    assert first.title == "Запись ченджлога 2026-11-28"
    assert heading.title and len(heading.title) == 300
    assert unreleased.published_at is None
    assert all(record.text is None for record in result.records)
    assert set(first.as_event()) == {
        "external_id",
        "revision",
        "url",
        "published_at",
        "title",
        "text",
        "deleted",
    }


@pytest.mark.parametrize(
    "response",
    [
        _head(SHA_A, public=False),
        AdapterResponse(404, {}, b"", BRANCH_PAGE),
        _head(SHA_A, repository_id=16),
    ],
)
async def test_github_rechecks_public_identity_before_cursor_reuse(
    response: AdapterResponse,
) -> None:
    fetch = Responses(response)
    with pytest.raises(SourceUnavailable):
        await GitHubWebReader(fetch, fetch).read_changelog(SOURCE, cursor=SHA_A)
    assert [request[0] for request in fetch.requests] == [BRANCH_PAGE]


async def test_github_exposes_rate_limit_without_advancing() -> None:
    retry_at = (datetime.now(UTC) + timedelta(minutes=10)).replace(microsecond=0)
    fetch = Responses(
        AdapterResponse(
            403,
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(retry_at.timestamp()))},
            b"",
            BRANCH_PAGE,
        )
    )
    with pytest.raises(SourceRateLimited) as outcome:
        await GitHubWebReader(fetch, fetch).read_changelog(SOURCE)
    assert outcome.value.retry_at == retry_at


async def test_github_does_not_import_different_file() -> None:
    fetch = Responses(_head(SHA_A), _file("- 2026-11-29 — Правка", SHA_A, path="README.md"))
    with pytest.raises(SourceAdapterError, match="адрес файла ченджлога"):
        await GitHubWebReader(fetch, fetch).read_changelog(SOURCE)


def _push(**overrides: object) -> bytes:
    payload = {
        "repository": {"id": 15, "full_name": "example/project"},
        "ref": "refs/heads/release/stable",
        "deleted": False,
        "size": 1,
        "commits": [{"added": [], "modified": ["README.md"], "removed": []}],
    }
    return json.dumps(payload | overrides).encode()


def test_github_push_identifies_path_and_requires_recheck_on_incomplete_delivery() -> None:
    assert github_push_identity(_push()) == 15
    assert not github_changelog_push(_push(), SOURCE)
    assert github_changelog_push(_push(size=2), SOURCE)
    assert github_changelog_push(_push(deleted=True), SOURCE)
    assert github_changelog_push(_push(forced=True), SOURCE)
    assert github_changelog_push(_push(created=True), SOURCE)
    assert github_changelog_push(_push(commits=[{"added": ["docs/CHANGELOG.md"]}]), SOURCE)
    assert not github_changelog_push(_push(ref="refs/heads/main", deleted=True), SOURCE)
    assert not github_changelog_push(
        _push(repository={"id": 16, "full_name": "example/project"}), SOURCE
    )


def _telegram(
    *,
    update_id: int = 181,
    edited: bool = False,
    fields: Mapping[str, object] | None = None,
    chat_fields: Mapping[str, object] | None = None,
) -> bytes:
    kind = "edited_channel_post" if edited else "channel_post"
    message = {
        "message_id": 7,
        "date": 1796083200,
        "chat": {
            "id": CHANNEL.chat_id,
            "type": "channel",
            "username": "publisher_alpha",
            "title": "Публичная лента",
        }
        | dict(chat_fields or {}),
        "caption": "Публикация с вложением",
    }
    if edited:
        message["edit_date"] = 1796140800
        message["caption"] = "Изменённая публикация"
    return json.dumps({"update_id": update_id, kind: message | dict(fields or {})}).encode()


def test_telegram_keeps_original_publication_date_on_edit_and_masks_content() -> None:
    original = _telegram()
    edited = _telegram(update_id=182, edited=True)
    first = normalize_telegram_update(original, CHANNEL)
    second = normalize_telegram_update(edited, CHANNEL, include_content=True)

    assert telegram_channel_id(original) == CHANNEL.chat_id
    assert first is not None and second is not None
    assert first.external_id == second.external_id == "-1001234567890:7"
    assert first.url == second.url == "https://t.me/publisher_alpha/7"
    assert first.published_at == second.published_at == datetime.fromtimestamp(1796083200, UTC)
    assert first.revision != second.revision
    assert first.text is None
    assert second.text == "Изменённая публикация"
    assert normalize_telegram_update(edited, CHANNEL, include_content=True) == second


def test_telegram_checks_channel_before_touching_message_and_caps_title() -> None:
    unrelated = _telegram(chat_fields={"id": -1009999999999}, fields={"date": None})
    assert normalize_telegram_update(unrelated, CHANNEL, include_content=True) is None
    assert telegram_channel_id(_telegram(chat_fields={"type": "group"})) is None
    assert normalize_telegram_update(b'{"update_id":182,"message":{}}', CHANNEL) is None

    hidden = normalize_telegram_update(
        _telegram(chat_fields={"username": None, "title": "ь" * 400}), CHANNEL
    )
    assert hidden and hidden.url == "https://t.me/c/1234567890/7"
    assert hidden.title and len(hidden.title) == 300


@pytest.mark.parametrize(
    ("chat_id", "channel_id"),
    [(-1_000_000_000_001, 1), (-1_997_852_516_352, 997_852_516_352)],
)
def test_telegram_converts_bot_id_to_participant_link(chat_id: int, channel_id: int) -> None:
    update = _telegram(chat_fields={"id": chat_id, "username": None})
    assert telegram_channel_id(update) == chat_id
    record = normalize_telegram_update(update, TelegramBotChannel(chat_id))
    assert record is not None
    assert record.external_id == f"{chat_id}:7"
    assert record.url == f"https://t.me/c/{channel_id}/7"


@pytest.mark.parametrize("chat_id", [-1_000_000_000_000, -1_997_852_516_353])
def test_telegram_rejects_ids_outside_the_channel_range(chat_id: int) -> None:
    with pytest.raises(SourceAdapterError, match="Ожидается числовой ID Telegram-канала"):
        telegram_channel_id(_telegram(chat_fields={"id": chat_id}))


def test_telegram_two_edits_in_same_second_keep_distinct_revisions() -> None:
    first = normalize_telegram_update(_telegram(update_id=182, edited=True), CHANNEL)
    second = normalize_telegram_update(_telegram(update_id=183, edited=True), CHANNEL)
    assert first and second and first.revision != second.revision
    with pytest.raises(SourceAdapterError):
        normalize_telegram_update(_telegram(edited=True, fields={"edit_date": 1}), CHANNEL)


async def test_rss_keeps_guid_uses_publication_date_and_masks_text_by_default() -> None:
    feed = b"""<?xml version="1.0"?>
        <rss version="2.0"><channel>
          <title>Publisher</title>
          <item><guid isPermaLink="false">stable-1</guid><title>First</title>
            <link>/news/first</link><pubDate>Tue, 01 Dec 2026 14:12:00 +0200</pubDate>
            <description>&lt;p&gt;Words &amp;amp; evidence.&lt;/p&gt;</description>
          </item>
          <item><guid isPermaLink="false">malformed-item</guid><link>http://example.org</link></item>
          <item><guid>https://publisher.example/news/second</guid><title>Second</title></item>
        </channel></rss>"""
    response = AdapterResponse(200, {}, feed, "https://publisher.example/feeds/real.xml")
    fetch = Responses(response, response, response)
    initial = await read_feed(fetch, FEED_URL)
    same = await read_feed(fetch, FEED_URL, cursor=initial.next_cursor)
    authorized = await read_feed(fetch, FEED_URL, cursor=initial.next_cursor, include_content=True)

    assert initial.advance_cursor
    first, second = initial.records
    assert first.external_id == "stable-1"
    assert first.url == "https://publisher.example/news/first"
    assert first.published_at == datetime(2026, 12, 1, 12, 12, tzinfo=UTC)
    assert first.text is None and second.published_at is None
    assert not same.records and not same.advance_cursor
    assert authorized.records[0].text == "Words & evidence."
    assert authorized.records[0].external_id == first.external_id


async def test_rdf_rss_preserves_item_identity_and_publication_date() -> None:
    feed = b"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
        xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/"
        xml:base="/news/">
        <channel rdf:about="https://publisher.example/feed.rss">
            <title>News</title>
        </channel>
        <item rdf:about="stable" xml:base="2026/">
            <title>Release</title><link>article</link>
            <dc:date>2026-12-02T10:00:00+01:00</dc:date>
            <description>Release details</description>
        </item>
    </rdf:RDF>"""
    response = AdapterResponse(200, {"content-type": "application/rss+xml"}, feed, FEED_URL)
    fetch = Responses(response, response)
    result = await read_feed(fetch, FEED_URL)
    record = result.records[0]
    assert record.external_id == "https://publisher.example/news/2026/stable"
    assert record.url == "https://publisher.example/news/2026/article"
    assert record.published_at == datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
    assert record.text is None
    same = await read_feed(fetch, FEED_URL, cursor=result.next_cursor)
    assert not same.records and not same.advance_cursor


async def test_atom_uses_xml_base_and_preserves_missing_original_date() -> None:
    feed = b"""<feed xmlns="http://www.w3.org/2005/Atom" xml:base="../archive/">
        <entry xml:base="2026/">
          <id>tag:publisher.example,2026:item-13</id>
          <title>Data and evidence</title><link href="a.html"/>
          <updated>2026-12-02T12:00:13Z</updated>
          <content type="html">&lt;p&gt;Confirmed data&lt;/p&gt;</content>
        </entry>
        <entry><id>tag:publisher.example,2026:item-14</id><title>Initial timestamp</title>
          <link href="b.html"/><published>2026-11-17T08:00:00+01:00</published>
          <updated>2026-12-02T12:00:13Z</updated>
        </entry>
      </feed>"""
    result = await read_feed(
        Responses(AdapterResponse(200, {}, feed, "https://publisher.example/rss/feed.xml")),
        FEED_URL,
        include_content=True,
    )
    first, second = result.records
    assert first.url == "https://publisher.example/archive/2026/a.html"
    assert first.published_at is None and first.text == "Confirmed data"
    assert second.published_at == datetime(2026, 11, 17, 7, 0, tzinfo=UTC)


async def test_feed_dtd_and_missing_records_do_not_advance_the_cursor() -> None:
    for data in (
        b'<!DOCTYPE rss><rss version="2.0"><channel/></rss>',
        b'<rss version="2.0"><channel><item><title>Missing URL</title></item></channel></rss>',
    ):
        with pytest.raises(SourceAdapterError):
            await read_feed(Responses(AdapterResponse(200, {}, data, FEED_URL)), FEED_URL)


async def test_website_keeps_same_origin_canonical_and_filters_markup() -> None:
    body = b"""<html><head><title>A public report</title>
        <meta property="article:published_time" content="2026-11-28T00:00:00Z">
        <link rel="canonical" href="/reports/current"></head>
        <body><main><p>Original <b>publication</b></p>
        <script>instrumentation()</script><style>.layout { color: red }</style>
        </main></body></html>"""
    response = AdapterResponse(200, {"content-type": "text/html; charset=utf-8"}, body, PAGE_URL)
    fetch = Responses(response, response, response)
    first = await read_web_page(fetch, PAGE_URL)
    repeated = await read_web_page(fetch, PAGE_URL, cursor=first.next_cursor)
    authorized = await read_web_page(
        fetch, PAGE_URL, cursor=first.next_cursor, include_content=True
    )
    item = first.records[0]

    assert item.url == "https://publisher.example/reports/current"
    assert item.published_at == datetime(2026, 11, 28, tzinfo=UTC)
    assert item.title == "A public report" and item.text is None
    assert not repeated.records
    assert authorized.records[0].external_id == item.external_id
    assert authorized.records[0].text == "Original publication"


async def test_public_page_keeps_configured_identity_and_unknown_publication_time() -> None:
    body = b'<title>Public</title><link rel="canonical" href="https://alternate.example/new">'
    response = AdapterResponse(
        200, {"last-modified": "Wed, 02 Dec 2026 12:00:00 GMT"}, body, PAGE_URL
    )
    result = await read_web_page(Responses(response), PAGE_URL)
    assert result.records[0].url == PAGE_URL
    assert result.records[0].published_at is None


@pytest.mark.parametrize("status", [401, 403, 404, 410])
async def test_public_fetch_reports_lost_access(status: int) -> None:
    with pytest.raises(SourceUnavailable):
        await read_web_page(Responses(AdapterResponse(status, {}, b"", PAGE_URL)), PAGE_URL)
