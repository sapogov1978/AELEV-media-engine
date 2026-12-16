import json
from datetime import timedelta
from uuid import UUID

import pytest
from conftest import editor_principal, run_cli
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_editorial_selection import _METHOD, _REASON, _TOPIC
from test_editorial_selection import selection_client as selection_client
from test_openai_runtime import _tick
from test_security_api import csrf
from test_telegram_preview import _page

from aelev_media_engine import source_sync
from aelev_media_engine.ai.responses import OpenAIResponses, ResponsesResult
from aelev_media_engine.ai.runtime import build_configured_job_handlers
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.external_preparation import EXTERNAL_PREPARATION_KIND
from aelev_media_engine.editorial.fact_check_jobs import FACT_CHECK_KIND
from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.editorial.selection import SELECTION_KIND
from aelev_media_engine.editorial.selection_models import (
    EditorialCandidateDecision,
    EditorialSelection,
)
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.scheduling import schedule_for
from aelev_media_engine.security.egress import ExternalResponse
from aelev_media_engine.sources.models import SourceHistory, SourceRevision
from aelev_media_engine.sources.schemas import SourceOperation, SourceUpdate
from aelev_media_engine.sources.service import (
    SOURCE_REVISION_KIND,
    get_source,
    prepare_source_revision,
    update_source,
)
from aelev_media_engine.worker import run_batch

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("daily_backup_done")]
_PATH = "/api/v1/sources/external"
_URL = "https://t.me/mql5ru"
_TITLE = "Как меняется ликвидность после открытия торгов"
_FEEDBACK = "Назовите конкретный способ сравнения."


@pytest.fixture
def channel(monkeypatch: pytest.MonkeyPatch) -> None:
    stamp = (utc_now() - timedelta(minutes=10)).isoformat()
    body = (
        _page(101, date=stamp)
        .body.decode()
        .replace("<span>1 views</span>", f'<div class="tgme_widget_message_text">{_METHOD}</div>')
        .encode()
    )

    async def transport(_scope: object, url: str, **kwargs: object) -> ExternalResponse:
        assert url == "https://t.me/s/mql5ru"
        return ExternalResponse(200, "text/html", {}, body, url)

    monkeypatch.setattr(source_sync, "request_external", transport)


async def _previous_read(
    client: AsyncClient, sessions: async_sessionmaker[AsyncSession], source_id: UUID, stored: bool
) -> int:
    # Имитируем прежнюю установку, которая прочитала сообщение до включения анализа.
    owner = await editor_principal(client, sessions)
    async with sessions.begin() as session:
        source = await update_source(
            session,
            source_id,
            SourceUpdate(permissions=frozenset([SourceOperation.STORE] if stored else [])),
            owner,
        )
        snapshot = source_sync._snapshot(source)
    batch = await source_sync._read_public_source(snapshot, sessions=sessions)
    async with sessions.begin() as session:
        await source_sync._import_read(session, snapshot, batch)
        source = await get_source(session, source_id, lock=True)
        assert source.cursor
        if source.adapter == "telegram":
            source.cursor = source.cursor.replace("v2:", "v1:", 1)
        source.last_read_at = utc_now() - timedelta(days=1)
    result = await run_batch(sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    assert result.succeeded == 1
    return snapshot.policy_version


@pytest.mark.parametrize("adapter", ["rss", "web"])
async def test_poll_revisits_unchanged_document_stored_before_analysis(
    selection_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    adapter: str,
) -> None:
    url = "https://example.org/news"
    if adapter == "rss":
        mime = "application/rss+xml"
        body = (
            f"<rss><channel><item><link>{url}</link>"
            f"<description>{_METHOD}</description></item></channel></rss>"
        )
    else:
        mime = "text/html"
        body = f"<html><head><title>Reports</title></head><body><p>{_METHOD}</p></body></html>"

    async def transport(_scope: object, endpoint: str, **kwargs: object) -> ExternalResponse:
        assert endpoint == url
        return ExternalResponse(200, mime, {}, body.encode(), url)

    monkeypatch.setattr(source_sync, "request_external", transport)
    client = selection_client
    added = await client.post(_PATH, headers=csrf(client), json={"url": url})
    assert added.status_code == 201, added.text
    source_id = UUID(added.json()["id"])
    previous = await _previous_read(client, database_sessions, source_id, stored=True)
    assert (await _tick(client))["succeeded"] == 2
    async with database_sessions() as session:
        source = await get_source(session, source_id)
        assert source.adapter == adapter and source.cursor
        revisions = list(
            await session.scalars(
                select(SourceRevision).order_by(SourceRevision.observation_number)
            )
        )
        assert [row.source_version for row in revisions] == [previous, previous + 1]
        assert revisions[0].text == revisions[1].text
        assert revisions[1].text and _METHOD in revisions[1].text
        assert revisions[1].prepared_at


@pytest.mark.usefixtures("channel")
@pytest.mark.parametrize(
    ("outcome", "previous_store"),
    [
        ("pass", None),
        ("pass", False),
        ("pass", True),
        ("reject", None),
        ("pause", None),
        ("unsupported", None),
    ],
)
async def test_telegram_to_reviewed_external_draft(
    selection_client: AsyncClient,
    migrated_schema: Settings,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    previous_store: bool | None,
) -> None:
    client = selection_client
    headers = csrf(client)
    body = {"url": _URL}
    added = await client.post(_PATH, headers=headers, json=body)
    assert added.status_code == 201, added.text
    assert added.json()["enabled"] is True
    path = f"{_PATH}/{added.json()['id']}"
    diagnostics = (await client.get(path + "/diagnostics")).json()
    assert set(diagnostics["permissions"]) == {"view", "store", "model"}
    assert (await client.post(_PATH, headers=headers, json=body)).json() == added.json()
    assert (await client.get(path + "/diagnostics")).json()["version"] == diagnostics["version"]
    source_id = UUID(added.json()["id"])
    previous = None
    if previous_store is not None:
        previous = await _previous_read(client, database_sessions, source_id, previous_store)
    calls = []

    async def respond(
        _self: OpenAIResponses,
        *,
        schema_name: str,
        model: str,
        input_text: str,
        wait_for_result: bool,
        **kwargs: object,
    ) -> ResponsesResult:
        assert wait_for_result
        payload = json.loads(input_text)
        calls.append(schema_name)
        data: dict[str, object]
        if schema_name == "aelev_editorial_selection_v1":
            assert payload["text"] == _METHOD
            data = {"topic": _TOPIC, "reason": _REASON}
        elif schema_name == "aelev_forward_comment_v1":
            assert payload["text"] == _METHOD and payload["editorial_reason"] == _REASON
            assert payload["feedback"] == (None if len(calls) == 2 else _FEEDBACK)
            data = {
                "title": _TITLE,
                "text": "Автор объясняет, зачем сравнивать глубину стакана в разные часы.",
                "evidence_excerpt": _METHOD if outcome != "unsupported" else "Нет такой цитаты",
            }
        else:
            assert schema_name == "aelev_external_review_v1"
            assert payload["source_text"] == _METHOD and payload["headline"] == _TITLE
            if outcome == "pause":
                result = await client.put(
                    path + "/enabled", headers=headers, json={"enabled": False}
                )
                assert result.status_code == 200
            data = dict.fromkeys(
                ("interest", "clarity", "usefulness", "gain", "style", "headline"), 85
            )
            data.update(
                supported=outcome == "pause" or (outcome == "pass" and len(calls) == 5),
                advice_fits=True,
                duplicate_of=None,
                feedback=_FEEDBACK,
            )
        return ResponsesResult(
            model=model,
            data=data,
            input_tokens=100,
            output_tokens=50,
            sources=(),
            web_search_calls=0,
        )

    monkeypatch.setattr(OpenAIResponses, "request_structured", respond)
    imported = await _tick(client)
    assert imported["failed"] == 0 and imported["succeeded"] == 2, imported
    configured = build_configured_job_handlers(database_sessions)
    handlers = {kind: configured[kind] for kind in (SELECTION_KIND, EXTERNAL_PREPARATION_KIND)}
    # Имитируем перезапуск между каждым запросом к модели.
    for _ in range(9):
        ran = await run_batch(
            database_sessions, handlers, max_jobs=1, schedule_due=schedule_for(handlers)
        )
        assert ran.failed == ran.lost_lease == 0, calls
        if not ran.claimed:
            break
    assert len(calls) == {"pass": 5, "reject": 7, "pause": 3, "unsupported": 2}[outcome]
    assert (await client.get("/api/v1/content/inbox")).json() == []
    async with database_sessions() as session:
        row = (await session.scalars(select(EditorialSelection))).one()
        assert row.progress
        assert (
            row.progress["stage"]
            == {
                "pass": "draft_created",
                "reject": "quality_rejected",
                "pause": "unavailable",
                "unsupported": "insufficient_evidence",
            }[outcome]
        )
        assert "text" not in row.progress and "title" not in row.progress
        assert await session.scalar(select(EditorialCandidateDecision)) is None
        revisions = (
            await session.scalars(
                select(SourceRevision).order_by(SourceRevision.observation_number)
            )
        ).all()
        assert len(revisions) == (2 if previous else 1) and revisions[-1].text == _METHOD
        if previous:
            assert revisions[0].source_version == previous
            assert revisions[0].text == (_METHOD if previous_store else None)
            assert revisions[-1].source_version == previous + 1
            current = await session.get(SourceHistory, (source_id, previous + 1))
            assert current and current.actor_id is None
            assert current.settings["permissions"] == ["model", "store", "view"]
            diagnostics = (await client.get(path + "/diagnostics")).json()
        draft = (await session.scalars(select(Draft))).one_or_none()
        checks = (await session.scalars(select(Job).where(Job.kind == FACT_CHECK_KIND))).all()
        assert len(checks) == int(outcome == "pass")
        if outcome != "pass":
            assert not draft and not row.draft_id
            return
        assert draft and draft.id == row.draft_id and draft.source_revision_id == row.revision_id
        assert (
            draft.source_url == _URL + "/101"
            and draft.attribution == "link"
            and not draft.author_approved
        )
    journal = await client.get("/api/v1/content/selection-journal?kind=external")
    assert journal.status_code == 200, journal.text
    [entry] = journal.json()
    assert entry["external_scores"] == [85, 85]
    assert UUID(entry["draft_id"]) == draft.id and entry["result"] == "draft_created"
    queue = (await client.get("/api/v1/content/external")).json()
    assert not queue["candidates"] and len(queue["items"]) == 1
    assert queue["items"][0]["title"] == _TITLE

    changed = await client.put(
        path + "/polling",
        headers=headers,
        json={
            "expected_version": diagnostics["version"],
            "poll_interval_seconds": 7200,
        },
    )
    assert changed.status_code == 200
    replay = await run_batch(database_sessions, handlers, schedule_due=schedule_for(handlers))
    assert replay.claimed == 0 and len(calls) == 5
    with pytest.raises(AssertionError, match="Откат удалит историю подготовки"):
        run_cli(migrated_schema, "alembic", "downgrade", "0079_story_review")


@pytest.mark.usefixtures("channel")
async def test_adding_again_preserves_pause_and_poll_interval(
    selection_client: AsyncClient,
) -> None:
    client = selection_client
    headers = csrf(client)
    added = await client.post(_PATH, headers=headers, json={"url": "@mql5ru"})
    assert added.status_code == 201 and added.json()["enabled"]
    path = f"{_PATH}/{added.json()['id']}"
    paused = await client.put(path + "/enabled", headers=headers, json={"enabled": False})
    assert paused.status_code == 200 and not paused.json()["enabled"]
    current = (await client.get(path + "/diagnostics")).json()
    changed = await client.put(
        path + "/polling",
        headers=headers,
        json={
            "expected_version": current["version"],
            "poll_interval_seconds": 600,
        },
    )
    assert changed.status_code == 200
    again = await client.post(_PATH, headers=headers, json={"url": _URL})
    assert again.status_code == 201 and again.json() == paused.json()
    assert (await client.get(path + "/diagnostics")).json() == changed.json()
    assert (await _tick(client))["claimed"] == 0
