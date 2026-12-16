import asyncio
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Literal
from uuid import UUID

import pytest
from conftest import editor_principal, run_cli
from httpx import ASGITransport, AsyncClient, Response
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_inbound import TICK_SECRET
from test_openai_runtime import _tick
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.ai.budget import AiBudget, AiUsage, AiUsageState, BudgetReservation
from aelev_media_engine.ai.responses import OpenAIResponses, ResponsesResult
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.selection_models import EditorialSelection
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_handlers import build_job_handlers
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Principal
from aelev_media_engine.security.models import SecurityAudit
from aelev_media_engine.sources.schemas import (
    SourceAccess,
    SourceDraft,
    SourceImportBatch,
    SourceImportEvent,
    SourceKind,
    SourceOperation,
    SourceUpdate,
)
from aelev_media_engine.sources.service import (
    import_source_batch,
    register_source,
    set_source_enabled,
    update_source,
)
from aelev_media_engine.worker import run_batch

pytestmark = pytest.mark.postgres
_TOPIC = "Исследования ликвидности"
_METHOD = "Автор сравнивает спред и глубину стакана в спокойные часы и после открытия."
_STORE = frozenset({SourceOperation.STORE, SourceOperation.VIEW})
_PERMISSIONS = _STORE | {SourceOperation.MODEL}
_INBOX = "/api/v1/content/inbox"


@pytest.fixture
async def selection_client(
    migrated_schema: Settings, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncClient]:
    monkeypatch.setenv("AELEV_MEDIA_OPENAI_API_KEY", "controlled-test-key")
    monkeypatch.setenv("AELEV_MEDIA_OPENAI_SELECTION_TOPICS", json.dumps([_TOPIC]))
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        inbound_settings=InboundSettings(tick_secret=SecretStr(TICK_SECRET)),
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://selection.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        yield client


async def _observe(
    session: AsyncSession,
    editor: Principal,
    name: str,
    records: tuple[SourceImportEvent, ...],
    *,
    permissions: frozenset[SourceOperation],
) -> tuple[UUID, list[str]]:
    source = await register_source(
        session,
        SourceDraft(
            adapter="selection-test",
            external_id=name,
            display_name=name,
            url=f"https://{name}.example.test/",
        ),
        principal=editor,
        now=utc_now() - timedelta(days=2),
    )
    await update_source(
        session,
        source.id,
        SourceUpdate(access=SourceAccess.PUBLIC, permissions=permissions),
        editor,
    )
    await set_source_enabled(session, source.id, True, editor, kind=SourceKind.EXTERNAL)
    updated = await import_source_batch(
        session, SourceImportBatch(source_id=source.id, records=records)
    )
    return source.id, [str(record.revision_id) for record in updated.records]


def _event(name: str, *, days_old: int | None = 1) -> SourceImportEvent:
    return SourceImportEvent(
        external_id=name,
        revision="1",
        url=f"https://market.example.test/{name}",
        published_at=utc_now() - timedelta(days=days_old) if days_old is not None else None,
        text=name,
    )


@pytest.mark.usefixtures("daily_backup_done")
@pytest.mark.parametrize("remove_post", [False, True])
async def test_signed_tick_only_admits_screened_external_sources(
    remove_post: bool,
    selection_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    migrated_schema: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Рекомендации прежней версии сохраняют ручное решение при миграции.
    # Здесь воспроизводим старую запись без задания автору.
    async def legacy_selection(session: AsyncSession, row: EditorialSelection) -> None:
        row.progress = None

    monkeypatch.setattr(
        "aelev_media_engine.editorial.external_preparation.start_preparation", legacy_selection
    )

    async def fail(*_args: object, **kwargs: object) -> ResponsesResult:
        raise AssertionError("Вызов модели до согласования оригинала")

    monkeypatch.setattr(OpenAIResponses, "request_structured", fail)
    editor = await editor_principal(selection_client, database_sessions)
    async with database_sessions.begin() as session:
        source_id, inbox = await _observe(
            session,
            editor,
            "allowed",
            (
                _event("relevant").model_copy(update={"text": _METHOD}),
                _event("routine", days_old=3),
                _event("undated", days_old=None),
                _event("expired", days_old=15),
            ),
            permissions=_PERMISSIONS,
        )
        _, metadata = await _observe(
            session, editor, "metadata", (_event("metadata-only"),), permissions=frozenset()
        )
        before_grant, previous = await _observe(
            session, editor, "before-grant", (_event("recorded-before-grant"),), permissions=_STORE
        )
        await update_source(session, before_grant, SourceUpdate(permissions=_PERMISSIONS), editor)
        _, private_result = await _observe(
            session,
            editor,
            "restricted-view",
            (_event("restricted-view"),),
            permissions=_PERMISSIONS - {SourceOperation.VIEW},
        )
    prepared = await run_batch(database_sessions, build_job_handlers(None))
    assert prepared.succeeded == 7
    from_source = "/api/v1/content/from-source"
    headers = csrf(selection_client)

    def draft(revision_id: str) -> dict[str, str]:
        return {
            "source_revision_id": revision_id,
            "language": "ru",
            "material_language": "en",
            "title": "Исходный заголовок",
            "text": "Сравнение полезно для исследования рынка.",
        }

    assert (await selection_client.get(_INBOX)).json() == []
    assert (
        await selection_client.post(from_source, headers=headers, json=draft(inbox[0]))
    ).status_code == 409
    selected = await _tick(selection_client)
    assert selected["succeeded"] == 2 and selected["failed"] == 0
    async with database_sessions() as session:
        assert await session.scalar(select(AiUsage)) is None
    journal = "/api/v1/content/selection-journal"
    log = await selection_client.get(journal, params={"kind": "external", "include_total": True})
    assert log.status_code == 200, log.text
    assert log.headers["X-Total-Count"] == "2"
    assert sorted(x["decision"] for x in log.json()) == ["recommended", "recommended"]
    [hidden] = [x for x in log.json() if x["source"] == "restricted-view"]
    assert hidden["url"] is hidden["title"] is hidden["reason"] is None
    excluded = await selection_client.get(
        journal, params={"kind": "external", "decision": "excluded", "source": "ALLOW"}
    )
    assert excluded.json() == []
    assert (await selection_client.post(journal, headers=headers, json={})).status_code == 405
    with pytest.raises(AssertionError, match="Откат удалит историю подготовки"):
        run_cli(migrated_schema, "alembic", "downgrade", "0019_editorial_selection")
    # У записей прежней версии не было истории автоматической подготовки.
    async with database_sessions.begin() as session:
        for selection in await session.scalars(select(EditorialSelection)):
            selection.progress = None
    run_cli(migrated_schema, "alembic", "downgrade", "0019_editorial_selection")
    run_cli(migrated_schema, "alembic", "upgrade", "head")
    visible = await selection_client.get(_INBOX)
    assert visible.status_code == 200, visible.text
    assert {item["id"]: item["selection_reason"] for item in visible.json()} == {
        inbox[0]: "Оригинал из подключённого источника.",
        private_result[0]: "Материал относится к теме «Внешний материал».",
    }
    assert all(item["candidate_status"] == "pending" for item in visible.json())
    queue_url = "/api/v1/content/external"
    collected = (await selection_client.get(queue_url)).json()
    assert collected["candidates"] == visible.json()
    assert collected["items"] == []
    page = await selection_client.get(
        _INBOX, params={"kind": "external", "include_total": True, "offset": 1, "limit": 1}
    )
    assert page.headers["X-Total-Count"] == "2"
    assert page.json() == visible.json()[1:2]
    for unavailable in (inbox[2], metadata[0], previous[0]):
        denied = await selection_client.post(from_source, headers=headers, json=draft(unavailable))
        assert denied.status_code == 409, denied.text
        assert denied.json()["detail"] == "Материал недоступен в рекомендациях."
    assert (await _tick(selection_client))["claimed"] == 0
    assert all(
        not item["original_text"] for item in visible.json() if item["id"] == private_result[0]
    )

    async def decide(revision_id: str, decision: str) -> Response:
        return await selection_client.put(
            f"{_INBOX}/{revision_id}/decision", headers=headers, json={"decision": decision}
        )

    assert (await decide(inbox[1], "accepted")).status_code == 409
    assert (
        await selection_client.post(from_source, headers=headers, json=draft(inbox[1]))
    ).status_code == 409
    assert (
        await selection_client.post(from_source, headers=headers, json=draft(inbox[0]))
    ).status_code == 409
    assert (await decide(private_result[0], "rejected")).status_code == 200
    assert (await decide(private_result[0], "accepted")).status_code == 409
    assert (
        await selection_client.post(from_source, headers=headers, json=draft(private_result[0]))
    ).status_code == 409

    accepted, retry = await asyncio.gather(
        decide(inbox[0], "accepted"), decide(inbox[0], "accepted")
    )
    assert accepted.status_code == retry.status_code == 200
    assert accepted.json()["editor_id"] == str(editor.actor_id)
    assert retry.json() == accepted.json()
    with pytest.raises(AssertionError, match="Нельзя убрать сохранённые решения"):
        run_cli(migrated_schema, "alembic", "downgrade", "0019_editorial_selection")
    assert (await selection_client.get("/api/v1/content")).json() == []
    listed = (await selection_client.get(_INBOX)).json()
    assert [(item["id"], item["candidate_status"]) for item in listed] == [(inbox[0], "accepted")]
    prepared_draft = await selection_client.post(from_source, headers=headers, json=draft(inbox[0]))
    assert prepared_draft.status_code == 201, prepared_draft.text
    assert prepared_draft.json()["revisions"][0]["text"] == draft(inbox[0])["text"]
    selected_queue = (await selection_client.get(queue_url)).json()
    assert selected_queue["candidates"] == []
    [item] = selected_queue["items"]
    assert item["draft_id"] == prepared_draft.json()["id"]
    assert (item["state"], item["source_revision_id"]) == ("review_pending", inbox[0])
    assert item["title"] == "Исходный заголовок"

    draft_url = f"/api/v1/content/{item['draft_id']}"
    version = prepared_draft.json()["version"]
    for language, title in (
        ("ru", "Заголовок новой редакции"),
        ("en", "Liquidity"),
        ("en", "Market liquidity"),
        ("en", "Market depth and liquidity"),
    ):
        revised = await selection_client.patch(
            draft_url,
            headers=headers,
            json={"version": version, "language": language, "title": title, "text": "Research"},
        )
        assert revised.status_code == 200, revised.text
        version = revised.json()["version"]
    [item] = (await selection_client.get(queue_url)).json()["items"]
    assert item["title"] == "Заголовок новой редакции"
    if remove_post:
        removed = await selection_client.delete(
            draft_url, headers=headers, params={"version": version}
        )
        assert removed.status_code == 204, removed.text
        page = await selection_client.get(
            _INBOX, params={"kind": "external", "include_total": True}
        )
        assert page.headers["X-Total-Count"] == "0"
        assert page.json() == []
        queue = (await selection_client.get(queue_url)).json()
        assert queue["items"] == queue["candidates"] == []
        return

    async with database_sessions.begin() as session:
        await update_source(session, source_id, SourceUpdate(permissions=_STORE), editor)
    assert (await selection_client.get(_INBOX)).json() == []
    assert (
        await selection_client.post(from_source, headers=headers, json=draft(inbox[0]))
    ).status_code == 409
    async with database_sessions.begin() as session:
        await set_source_enabled(session, source_id, False, editor, kind=SourceKind.EXTERNAL)
    [hidden] = (await selection_client.get(queue_url)).json()["items"]
    assert hidden["state"] == "source_unavailable"
    assert hidden["title"] is None and hidden["url"] is None

    path = f"/api/v1/sources/external/{source_id}"
    preview = (await selection_client.get(path + "/removal")).json()
    assert preview["unpublished"] == 1 and preview["published"] == 0
    result = await selection_client.delete(
        path, headers=headers, params={"confirmation": preview["confirmation"]}
    )
    assert result.status_code == 204
    assert (await selection_client.get(queue_url)).json()["items"] == []
    assert (await selection_client.get(draft_url)).status_code == 404


@pytest.mark.parametrize("phase", ["before_request", "after_request"])
@pytest.mark.usefixtures("daily_backup_done")
async def test_selection_discards_old_policy_and_only_bills_sent_request(
    selection_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    phase: Literal["before_request", "after_request"],
) -> None:
    editor = await editor_principal(selection_client, database_sessions)
    async with database_sessions.begin() as session:
        source_id, _ = await _observe(
            session, editor, "policy-change", (_event("relevant"),), permissions=_PERMISSIONS
        )
    assert (await run_batch(database_sessions, build_job_handlers(None))).succeeded == 1
    assert (await _tick(selection_client))["succeeded"] == 1
    [original] = (await selection_client.get(_INBOX)).json()
    decision = await selection_client.put(
        f"{_INBOX}/{original['id']}/decision",
        headers=csrf(selection_client),
        json={"decision": "accepted"},
    )
    assert decision.status_code == 200
    calls = 0

    async def revoke() -> None:
        async with database_sessions.begin() as session:
            await update_source(session, source_id, SourceUpdate(permissions=_STORE), editor)
            if phase == "before_request":
                await update_source(
                    session, source_id, SourceUpdate(permissions=_PERMISSIONS), editor
                )

    reserve = AiBudget.reserve

    async def reserve_then_change_policy(
        budget: AiBudget,
        *,
        task: str,
        model: str,
        prompt_version: str,
        schema_version: int,
        maximum_microusd: int,
    ) -> BudgetReservation:
        result = await reserve(
            budget,
            task=task,
            model=model,
            prompt_version=prompt_version,
            schema_version=schema_version,
            maximum_microusd=maximum_microusd,
        )
        if phase == "before_request":
            await revoke()
        return result

    async def request(
        _instance: OpenAIResponses,
        *,
        model: str,
        **_options: object,
    ) -> ResponsesResult:
        nonlocal calls
        calls += 1
        await revoke()
        return ResponsesResult(
            model=model,
            data={"title": None, "text": None, "evidence_excerpt": None},
            input_tokens=100,
            output_tokens=25,
            sources=(),
            web_search_calls=0,
        )

    monkeypatch.setattr(AiBudget, "reserve", reserve_then_change_policy)
    monkeypatch.setattr(OpenAIResponses, "request_structured", request)
    result = await _tick(selection_client)
    assert result["succeeded"] == 1 and result["failed"] == 0
    visible = await selection_client.get(_INBOX)
    assert visible.status_code == 200, visible.text
    if phase == "before_request":
        assert calls == 0 and visible.json() == []
    else:
        assert calls == 1 and visible.json() == []
    async with database_sessions() as session:
        assert await session.scalar(select(EditorialSelection)) is not None
        audit = await session.scalar(
            select(SecurityAudit.id).where(
                SecurityAudit.action == "external_preparation.model_admitted"
            )
        )
        usage = await session.scalar(select(AiUsage).where(AiUsage.task == "forward_comment"))
        assert usage is not None and usage.prompt_version == "external-author-v2"
        if phase == "before_request":
            assert audit is None and usage.status == AiUsageState.CANCELLED
        else:
            assert audit is not None and usage.status == AiUsageState.SETTLED


@pytest.mark.usefixtures("daily_backup_done")
async def test_repeated_originals_do_not_start_paid_work(
    selection_client: AsyncClient, database_sessions: async_sessionmaker[AsyncSession]
) -> None:
    editor = await editor_principal(selection_client, database_sessions)
    async with database_sessions.begin() as session:
        for name in ("one", "two"):
            await _observe(
                session,
                editor,
                name,
                (_event(name).model_copy(update={"text": _METHOD}),),
                permissions=_PERMISSIONS,
            )
    assert (await run_batch(database_sessions, build_job_handlers(None))).succeeded == 2
    assert (await _tick(selection_client))["succeeded"] == 2
    [candidate] = (await selection_client.get(_INBOX)).json()
    denied = await selection_client.put(
        f"{_INBOX}/{candidate['id']}/decision",
        headers=csrf(selection_client),
        json={"decision": "rejected"},
    )
    assert denied.status_code == 200
    assert (await _tick(selection_client))["claimed"] == 0
    async with database_sessions() as session:
        rows = await session.scalars(select(EditorialSelection))
        assert sorted(str((row.progress or {}).get("stage")) for row in rows) == [
            "duplicate",
            "rejected",
        ]
        assert await session.scalar(select(AiUsage)) is None
