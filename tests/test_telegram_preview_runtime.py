from datetime import timedelta
from time import time
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_security_integration import tick_headers
from test_source_provider_flow import TELEGRAM_KEY, _editor, _source_revisions
from test_source_provider_flow import source_client as source_client

from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.source_adapters.contracts import (
    Fetch,
    SourceBatch,
    SourcePreview,
    SourceRecord,
    SourceUnavailable,
)
from aelev_media_engine.source_adapters.telegram import sources as telegram_sources
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.schemas import SourceAccess, SourceStatus


@pytest.mark.postgres
async def test_telegram_source_preview_is_read_only_and_registration_saves_the_title(
    source_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    published_at = utc_now().replace(microsecond=0)
    title = "MQL5 Алготрейдинг"
    channel_url = "https://t.me/mql5ru"
    latest_url = f"{channel_url}/123"
    requests = []

    async def preview(
        _fetch: Fetch, username: str, *, cursor: str | None, include_content: bool
    ) -> SourceBatch:
        requests.append((username, cursor))
        return SourceBatch(
            (),
            None,
            preview=SourcePreview(title, "Разборы торговых систем", latest_url, published_at),
        )

    monkeypatch.setattr(telegram_sources, "read_telegram_preview", preview)
    path = "/api/v1/sources/external"
    body = {"url": "@MQL5RU"}
    assert (await source_client.post(f"{path}/preview", json=body)).status_code == 401
    headers = await _editor(source_client)
    assert (await source_client.post(f"{path}/preview", json=body)).status_code == 403
    checked = await source_client.post(f"{path}/preview", headers=headers, json=body)
    assert checked.status_code == 200, checked.text
    assert checked.json() == {
        "url": channel_url,
        "display_name": title,
        "publicly_readable": True,
        "description": "Разборы торговых систем",
        "latest_post_url": latest_url,
        "latest_post_at": published_at.isoformat().replace("+00:00", "Z"),
    }
    assert (await source_client.get(path)).json() == []
    added = await source_client.post(path, headers=headers, json={"url": "mql5ru"})
    assert added.status_code == 201, added.text
    record = added.json()
    assert record["display_name"] == title and record["url"] == channel_url
    assert record["enabled"] is True
    assert (await source_client.get(path)).json() == [record]

    title = "Новое название MQL5"
    updated = await source_client.patch(f"{path}/{record['id']}", headers=headers, json=body)
    assert updated.status_code == 200 and updated.json() == {**record, "display_name": title}
    assert requests == [("mql5ru", None)] * 3


@pytest.mark.postgres
@pytest.mark.usefixtures("daily_backup_done")
async def test_telegram_preview_source_polls_without_bot_and_preserves_cursor_on_access_loss(
    source_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    published_at = utc_now().replace(microsecond=0) - timedelta(minutes=5)
    checkpoint = "first-telegram-preview"
    title = "MQL5 Алготрейдинг"
    channel_preview = None
    post = SourceRecord(
        external_id="@mql5ru:123",
        revision="preview:123",
        url="https://t.me/mql5ru/123",
        published_at=published_at,
    )
    requested: list[tuple[str, str | None]] = []

    async def preview(
        _fetch: Fetch, username: str, *, cursor: str | None, include_content: bool
    ) -> SourceBatch:
        requested.append((username, cursor))
        if cursor == checkpoint:
            raise SourceUnavailable("Предпросмотр больше недоступен")
        return SourceBatch((post,), checkpoint, advance_cursor=True, preview=channel_preview)

    monkeypatch.setattr(telegram_sources, "read_telegram_preview", preview)
    headers = await _editor(source_client)
    registered = await source_client.post(
        "/api/v1/sources/external", headers=headers, json={"url": "https://t.me/mql5ru"}
    )
    assert registered.status_code == 201, registered.text
    source_id = UUID(registered.json()["id"])
    source_url = f"/api/v1/sources/external/{source_id}"
    assert registered.json() == {
        "id": str(source_id),
        "url": "https://t.me/mql5ru",
        "enabled": True,
        "display_name": "@mql5ru",
    }
    assert requested == [("mql5ru", None)]

    assert not await _source_revisions(database_sessions, str(source_id))
    async with database_sessions.begin() as session:
        registered_source = await session.get_one(Source, source_id)
        registered_source.created_at = published_at
    channel_preview = SourcePreview(title=title)
    first_tick_headers = tick_headers(uuid4(), int(time()))
    first_tick = await source_client.post("/internal/tick", headers=first_tick_headers)
    assert first_tick.status_code == 200
    assert first_tick.json()["claimed"] == first_tick.json()["succeeded"] == 2
    assert requested == [("mql5ru", None), ("mql5ru", None)]
    refreshed = (await source_client.get(source_url)).json()
    assert refreshed == {**registered.json(), "display_name": title}

    (only_revision,) = await _source_revisions(database_sessions, str(source_id))
    assert only_revision.source_id == source_id
    assert only_revision.source_name == title
    assert only_revision.external_id == post.external_id and only_revision.url == post.url
    assert only_revision.published_at == published_at and only_revision.prepared_at is not None
    assert only_revision.title is None and only_revision.text is None

    duplicate = await source_client.post("/internal/tick", headers=first_tick_headers)
    assert duplicate.status_code == 200 and duplicate.json()["status"] == "duplicate"
    assert requested == [("mql5ru", None), ("mql5ru", None)]
    delivery = await source_client.post(
        "/webhooks/telegram",
        headers={"X-Telegram-Bot-Api-Secret-Token": TELEGRAM_KEY},
        json={
            "update_id": 123,
            "channel_post": {
                "chat": {"id": -1001234567890, "type": "channel", "username": "mql5ru"},
                "message_id": 123,
                "date": int(published_at.timestamp()),
                "text": "Отдельное событие Telegram Bot API",
            },
        },
    )
    assert delivery.status_code == 202
    assert await _source_revisions(database_sessions, str(source_id)) == [only_revision]

    async with database_sessions.begin() as session:
        source = await session.get(Source, source_id)
        assert source is not None and source.poll_job_id is not None
        assert source.external_id == "@mql5ru" and source.cursor == checkpoint
        previous_job = await session.get(Job, source.poll_job_id)
        assert previous_job is not None
        prior = utc_now() - timedelta(days=2)
        source.last_read_at = prior
        previous_job.created_at = prior

    revoked_tick = await source_client.post(
        "/internal/tick", headers=tick_headers(uuid4(), int(time()))
    )
    assert revoked_tick.status_code == 200
    assert revoked_tick.json()["claimed"] == revoked_tick.json()["succeeded"] == 1
    assert requested == [("mql5ru", None), ("mql5ru", None), ("mql5ru", checkpoint)]
    async with database_sessions() as session:
        source = await session.get(Source, source_id)
        assert source is not None
        assert source.status == SourceStatus.PAUSED and source.access == SourceAccess.REVOKED
        assert source.cursor == checkpoint
        assert source.display_name == title
    assert await _source_revisions(database_sessions, str(source_id)) == [only_revision]


@pytest.mark.postgres
async def test_enabling_telegram_candidate_rechecks_preview_without_re_registration(
    source_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def preview(
        _fetch: Fetch, username: str, *, cursor: str | None, include_content: bool
    ) -> SourceBatch:
        nonlocal calls
        assert username == "briefs" and cursor is None and not include_content
        calls += 1
        if calls <= 2:
            raise SourceUnavailable("Канал пока недоступен")
        return SourceBatch((), None, preview=SourcePreview(title="Сводка дня"))

    monkeypatch.setattr(telegram_sources, "read_telegram_preview", preview)
    headers = await _editor(source_client)
    path = "/api/v1/sources/external"
    response = await source_client.post(path, headers=headers, json={"url": "@briefs"})
    record = response.json()
    assert response.status_code == 201 and record["enabled"] is False
    source_id = UUID(record["id"])
    async with database_sessions() as session:
        initial = await session.get_one(Source, source_id)
        registered, version = initial.created_at, initial.policy_version

    switch = f"{path}/{source_id}/enabled"
    unconfirmed = await source_client.put(switch, headers=headers, json={"enabled": True})
    assert unconfirmed.status_code == 409 and "Повторите включение" in unconfirmed.text
    async with database_sessions() as session:
        pending = await session.get_one(Source, source_id)
        assert pending.policy_version == version and pending.access == SourceAccess.UNVERIFIED
    for enabled in (True, True, False, True):
        saved = await source_client.put(switch, headers=headers, json={"enabled": enabled})
        assert saved.status_code == 200, saved.text
        assert saved.json() == {**record, "enabled": enabled, "display_name": "Сводка дня"}
    assert calls == 3
    async with database_sessions() as session:
        active = await session.get_one(Source, source_id)
        assert active.created_at == registered
        assert active.status == SourceStatus.ACTIVE and active.access == SourceAccess.PUBLIC
        assert active.external_id == "@briefs" and active.observation_number == 0


@pytest.mark.postgres
@pytest.mark.usefixtures("unavailable_telegram_preview")
async def test_candidate_change_during_telegram_recheck_prevents_activation(
    source_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers = await _editor(source_client)
    path = "/api/v1/sources/external"
    candidate = await source_client.post(path, headers=headers, json={"url": "@briefs"})
    source_id = UUID(candidate.json()["id"])

    async def preview(
        _fetch: Fetch, username: str, *, cursor: str | None, include_content: bool
    ) -> SourceBatch:
        from aelev_media_engine.sources.service import confirm_provider_source

        async with database_sessions.begin() as session:
            await confirm_provider_source(
                session,
                "telegram",
                "-1001234567890",
                provisional_id="@briefs",
                confirmed_url="https://t.me/briefs",
                now=utc_now(),
            )
        return SourceBatch((), None, preview=SourcePreview(title="Старое название"))

    monkeypatch.setattr(telegram_sources, "read_telegram_preview", preview)
    result = await source_client.put(
        f"{path}/{source_id}/enabled", headers=headers, json={"enabled": True}
    )
    assert result.status_code == 409, result.text
    async with database_sessions() as session:
        current = await session.get_one(Source, source_id)
        assert current.external_id == "-1001234567890"
        assert (
            current.status == SourceStatus.CANDIDATE and current.display_name != "Старое название"
        )
