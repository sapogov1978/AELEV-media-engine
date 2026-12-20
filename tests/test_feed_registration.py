from collections.abc import Collection
from time import time
from uuid import UUID, uuid4

import pytest
from conftest import editor_principal
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_security_integration import tick_headers
from test_source_provider_flow import SOURCE_API, _editor, _enable, _source_revisions
from test_source_provider_flow import source_client as source_client

from aelev_media_engine import source_sync
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalResponse
from aelev_media_engine.source_adapters.contracts import SourceAdapterError, revision_digest
from aelev_media_engine.sources.models import SourceHistory
from aelev_media_engine.sources.schemas import SourceDraft
from aelev_media_engine.sources.service import get_source, register_external_source

_URL = "https://bank.example/RSSnews.xml?kategorija=158&lang=sr_RS&konverzija=no"
_FEED = (
    b'<?xml version="1.0"?><rss version="2.0"><channel>'
    b"<item><link>https://bank.example/1</link><title>First</title></item>"
    b"<item><link>https://bank.example/2</link><title>Second</title></item>"
    b"</channel></rss>"
)


def _respond(monkeypatch: pytest.MonkeyPatch, body: bytes, mime: str = "text/html") -> list[str]:
    calls: list[str] = []

    async def transport(
        scope: CredentialScope, endpoint: str, **options: object
    ) -> ExternalResponse:
        allowed = options["allowed_content_types"]
        assert isinstance(allowed, Collection) and mime in allowed
        calls.append(scope.provider)
        return ExternalResponse(200, mime, {"content-type": mime}, body, endpoint)

    monkeypatch.setattr(source_sync, "request_external", transport)
    return calls


@pytest.mark.parametrize(
    "url", [_URL, "https://bank.example/news.rss", "https://bank.example/x.atom"]
)
@pytest.mark.parametrize(
    "body",
    [
        b"<html><title>Pristup je blokiran!</title></html>",
        b"<html><title>Temporarily unavailable</title></html>",
        _FEED[:-9],
    ],
)
async def test_html_or_broken_feed_is_never_registered_as_page(
    monkeypatch: pytest.MonkeyPatch, url: str, body: bytes
) -> None:
    _respond(monkeypatch, body)
    with pytest.raises(SourceAdapterError):
        await source_sync.resolve_external_source(url)


async def test_feed_without_extension_and_normal_html_are_distinct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://bank.example/news?format=.xml"
    _respond(monkeypatch, b"\xef\xbb\xbf" + _FEED)
    assert (await source_sync.resolve_external_source(url)).draft.adapter == "rss"
    _respond(monkeypatch, b"<html><title>News</title><p>See &lt;rss&gt;</p></html>")
    assert (await source_sync.resolve_external_source(url)).draft.adapter == "web"


@pytest.mark.postgres
@pytest.mark.usefixtures("daily_backup_done")
@pytest.mark.parametrize(("method", "paused"), [("POST", True), ("PATCH", False)])
async def test_correct_web_to_rss_keeps_identity_and_restarts_only_active_polling(
    source_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    paused: bool,
) -> None:
    headers = await _editor(source_client)
    principal = await editor_principal(source_client, database_sessions)
    async with database_sessions.begin() as session:
        # Состояние прежней регистрации, когда сервер вернул HTML с кодом 200.
        source = await register_external_source(
            session,
            SourceDraft(
                adapter="web",
                url=_URL,
                external_id="sha256:" + revision_digest(_URL),
                display_name="Bank",
                poll_interval_seconds=7200,
            ),
            principal,
            publicly_readable=True,
        )
        source.cursor = "html-cursor"
        source.last_read_at = source.created_at
        source_id, start, permissions = source.id, source.created_at, source.permissions

    path = f"{SOURCE_API}/{source_id}"
    target = SOURCE_API if method == "POST" else path
    if paused:
        stopped = await source_client.put(
            path + "/enabled", headers=headers, json={"enabled": False}
        )
        assert stopped.status_code == 200
    before = (await source_client.get(path + "/diagnostics")).json()
    _respond(monkeypatch, b"<html><title>Busy</title></html>")
    failed = await source_client.request(method, target, headers=headers, json={"url": _URL})
    assert failed.status_code == 422
    assert (await source_client.get(path + "/diagnostics")).json() == before

    calls = _respond(monkeypatch, _FEED)
    other = await source_client.patch(path, headers=headers, json={"url": _URL + "&other=1"})
    assert other.status_code == 409
    saved = await source_client.request(method, target, headers=headers, json={"url": _URL})
    assert saved.status_code == (201 if method == "POST" else 200)
    assert UUID(saved.json()["id"]) == source_id and saved.json()["enabled"] is not paused
    repeat = await source_client.post(SOURCE_API, headers=headers, json={"url": _URL})
    assert repeat.json() == saved.json()
    assert len((await source_client.get(SOURCE_API)).json()) == 1
    async with database_sessions() as session:
        source = await get_source(session, source_id)
        assert source.adapter == "rss" and source.policy_version == before["version"] + 1
        assert source.cursor is None and source.last_read_at is None
        assert source.created_at == start and source.poll_interval_seconds == 7200
        assert source.permissions == permissions and source.display_name == "Bank"
        history = await session.scalar(
            select(SourceHistory).where(
                SourceHistory.source_id == source_id, SourceHistory.version == source.policy_version
            )
        )
        assert history and history.action == "web_to_rss" and history.actor_id == principal.actor_id
    if paused:
        idle = await source_client.post(
            "/internal/tick", headers=tick_headers(uuid4(), int(time()))
        )
        assert idle.json()["claimed"] == 0 and "rss" not in calls
        await _enable(source_client, str(source_id), headers)
    tick = await source_client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
    assert tick.status_code == 200 and calls[-1] == "rss"
    records = await _source_revisions(database_sessions, str(source_id))
    assert {r.title for r in records} == {"First", "Second"}


@pytest.mark.postgres
@pytest.mark.usefixtures("daily_backup_done")
@pytest.mark.parametrize(
    ("response", "failure", "notice"),
    [
        (b"<!DOCTYPE html><html><title>Pristup je blokiran!</title></html>", "feed_html", "HTML"),
        (b"<rss>\n<channel>\n<item>private</channel>", "feed_xml", "Строка 3"),
    ],
)
async def test_bad_response_reports_format_and_keeps_poll_position(
    source_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    response: bytes,
    failure: str,
    notice: str,
) -> None:
    headers = await _editor(source_client)
    _respond(monkeypatch, _FEED, "application/rss+xml")
    saved = await source_client.post(SOURCE_API, headers=headers, json={"url": _URL})
    source_id = saved.json()["id"]
    async with database_sessions.begin() as session:
        source = await get_source(session, UUID(source_id))
        source.cursor = "previous"

    _respond(monkeypatch, response)
    preview = await source_client.post(SOURCE_API + "/preview", headers=headers, json={"url": _URL})
    assert preview.status_code == 422 and notice in preview.json()["detail"]
    assert "private" not in preview.text and "Pristup" not in preview.text
    result = await source_client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
    assert result.status_code == 200
    state = (await source_client.get(f"{SOURCE_API}/{source_id}/diagnostics")).json()
    assert state["adapter"] == "rss" and state["error"] == failure
    assert state["poll_state"] == "queued" and state["retry_at"]
    assert state["revisions"] == 0 and state["last_read_at"] is None
    async with database_sessions() as session:
        assert (await get_source(session, UUID(source_id))).cursor == "previous"


@pytest.mark.postgres
async def test_html_cannot_create_a_second_source_at_an_existing_feed_url(
    source_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await _editor(source_client)
    data = {"url": "https://bank.example/all-news"}
    _respond(monkeypatch, _FEED, "application/rss+xml")
    saved = await source_client.post(SOURCE_API, headers=headers, json=data)
    assert saved.status_code == 201
    _respond(monkeypatch, b"<html><title>Busy</title></html>")
    duplicate = await source_client.post(SOURCE_API, headers=headers, json=data)
    assert duplicate.status_code == 409
    assert (await source_client.get(SOURCE_API)).json() == [saved.json()]
