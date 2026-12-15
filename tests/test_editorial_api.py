import asyncio
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from conftest import accept_screened_candidate, editor_principal, run_cli
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine
from aelev_media_engine.editorial.fact_check_jobs import FACT_CHECK_KIND
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.sessions import hash_password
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
    SOURCE_REVISION_KIND,
    import_source_batch,
    prepare_source_revision,
    register_source,
    revoke_source_access,
    set_source_enabled,
    update_source,
)
from aelev_media_engine.worker import run_batch

_CONTENT = "/api/v1/content"
_AUTH = "/api/v1/auth"
_AUTHOR_PASSWORD = "local-editorial-test-password"


@pytest.fixture
async def editorial_client(migrated_schema: Settings) -> AsyncIterator[AsyncClient]:
    from test_editorial_images import ImageStorageFixture

    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        image_storage=ImageStorageFixture(),
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        yield client


async def _editorial_token(
    client: AsyncClient, name: str, role: str = "operator"
) -> dict[str, str]:
    response = await client.post(
        f"{_AUTH}/actors",
        headers=csrf(client),
        json={"login": name, "password": _AUTHOR_PASSWORD, "roles": [role]},
    )
    assert response.status_code == 201, response.text
    response = await client.post(
        f"{_AUTH}/token", json={"login": name, "password": _AUTHOR_PASSWORD}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.mark.postgres
async def test_editorial_own_post_and_actor_bound_idempotency(
    editorial_client: AsyncClient,
) -> None:
    client = editorial_client
    assert (await client.get(_CONTENT)).status_code == 401
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    writer = await _editorial_token(client, "writer", "editor")
    other = await _editorial_token(client, "other", "editor")
    request_key = {"Idempotency-Key": str(uuid4())}
    draft_input = {
        "language": "ru",
        "title": "Ликвидность рынка",
        "text": "Готовим исследование ликвидности.",
    }
    original = await client.post(_CONTENT, headers={**writer, **request_key}, json=draft_input)
    assert original.status_code == 201, original.text
    initial = original.json()
    assert initial["kind"] == "own" and initial["language"] == "ru" and initial["version"] == 1
    assert initial["source_revision_id"] is None
    assert initial["title"] == initial["revisions"][0]["title"] == draft_input["title"]
    original_id = initial["revisions"][0]["id"]
    url = f"{_CONTENT}/{initial['id']}"
    duplicate = await client.post(_CONTENT, headers={**writer, **request_key}, json=draft_input)
    assert duplicate.status_code == 201 and duplicate.json() == initial
    changed = {**draft_input, "title": "Другой материал"}
    conflict = await client.post(_CONTENT, headers={**writer, **request_key}, json=changed)
    assert conflict.status_code == 409
    assert (await client.get(url, headers=other)).status_code == 200
    listed = (await client.get(_CONTENT, headers=writer)).json()
    assert [(item["id"], item["title"]) for item in listed] == [(initial["id"], initial["title"])]
    independent = await client.post(_CONTENT, headers={**other, **request_key}, json=changed)
    assert independent.status_code == 201 and independent.json()["id"] != initial["id"]

    partial = {"version": 1, "language": "en", "text": "Researching liquidity."}
    rejected = await client.patch(url, headers=writer, json=partial)
    assert rejected.status_code == 409, rejected.text
    translation = await client.patch(
        url, headers=writer, json={**partial, "title": "Market liquidity"}
    )
    assert translation.status_code == 200, translation.text
    english = next(item for item in translation.json()["revisions"] if item["language"] == "en")
    assert english["title"] == "Market liquidity"
    assert english["original_revision_id"] == original_id and english["stale"] is False
    concurrent = await asyncio.gather(
        *(
            client.patch(
                url,
                headers=writer,
                json={"version": 2, "language": "ru", "text": f"Уточнение метода {number}."},
            )
            for number in (1, 2)
        )
    )
    assert {response.status_code for response in concurrent} == {200, 409}
    latest = (await client.get(url, headers=writer)).json()
    assert latest["version"] == 3
    assert [item["language"] for item in latest["revisions"]] == ["ru"]
    assert latest["title"] == latest["revisions"][0]["title"] == draft_input["title"]
    assert (await client.get(url + "/revisions", headers=writer)).status_code == 404
    cleared = await client.patch(
        url,
        headers=writer,
        json={"version": 3, "language": "ru", "title": None, "text": draft_input["text"]},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["title"] is None and cleared.json()["revisions"][0]["title"] is None

    editor_change = await client.patch(
        url,
        headers=csrf(client),
        json={
            "version": 4,
            "language": "ru",
            "title": "Редакторский заголовок",
            "text": draft_input["text"],
        },
    )
    assert editor_change.status_code == 200, editor_change.text
    history_url = url + "/edit-history"
    history = await client.get(history_url, headers=writer)
    assert history.status_code == 200, history.text
    editor_history = await client.get(history_url)
    assert editor_history.status_code == 200 and editor_history.json() == history.json()
    entries = history.json()
    assert [entry["login"] for entry in entries] == [
        "owner",
        "writer",
        "writer",
        "writer",
        "writer",
    ]
    assert entries[0] == {
        "created_at": editor_change.json()["revisions"][0]["created_at"],
        "login": "owner",
    }
    assert entries[-1] == {"created_at": initial["revisions"][0]["created_at"], "login": "writer"}
    assert "X-Total-Count" not in history.headers
    next_page = await client.get(
        history_url, headers=writer, params={"limit": 2, "offset": 2, "include_total": True}
    )
    assert next_page.headers["X-Total-Count"] == "5"
    assert next_page.status_code == 200 and next_page.json() == entries[2:4]
    assert (await client.get(history_url, headers=other)).json() == entries


@pytest.mark.postgres
async def test_editor_link_creates_material_without_registering_a_source(
    editorial_client: AsyncClient,
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    data = {
        "language": "sr-Latn",
        "url": "https://papers.example.test/liquidity",
        "title": "Dubina tržišta",
        "text": "Ova analiza je korisna za AELEV jer povezuje dubinu tržišta i likvidnost.",
    }
    invalid_date = await client.post(
        _CONTENT + "/external",
        headers=csrf(client),
        json={**data, "published_at": "0001-01-01T00:00:00+10:00"},
    )
    assert invalid_date.status_code in {409, 422}
    for days in (14, 15):
        expired = await client.post(
            _CONTENT + "/external",
            headers=csrf(client),
            json={**data, "published_at": (utc_now() - timedelta(days=days)).isoformat()},
        )
        assert expired.status_code == 409, expired.text
    submitted = await client.post(
        _CONTENT + "/external",
        headers=csrf(client),
        json={**data, "published_at": (utc_now() - timedelta(days=1)).isoformat()},
    )
    assert submitted.status_code == 201, submitted.text
    material = submitted.json()
    assert material["kind"] == "external" and material["attribution"] == "link"
    assert material["source_revision_id"] is None and material["source_url"] == data["url"]
    assert material["title"] == material["revisions"][0]["title"] == data["title"]
    sources = await client.get("/api/v1/sources/external")
    assert sources.status_code == 200 and sources.json() == []


@pytest.mark.postgres
async def test_sourced_draft_requires_current_metadata_and_reader_impact(
    editorial_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(client, database_sessions)
    now = utc_now()
    repository_url = "https://github.com/aelev/example"
    source_url = repository_url + "/blob/main/CHANGELOG.md"
    proof_url = repository_url + f"/blob/{'a' * 40}/CHANGELOG.md#L5-L8"
    async with database_sessions.begin() as session:
        internal = await register_source(
            session,
            SourceDraft(
                kind=SourceKind.DEVELOPMENT,
                adapter="github",
                url=source_url,
                display_name="AELEV Example",
                external_id="106",
            ),
            principal=editor,
        )
        external = await register_source(
            session,
            SourceDraft(
                adapter="rss",
                url="https://markets.example.test/feed.xml",
                external_id="market-blog",
                display_name="Market Blog",
            ),
            principal=editor,
        )
        for source, kind in ((internal, SourceKind.DEVELOPMENT), (external, SourceKind.EXTERNAL)):
            await update_source(
                session,
                source.id,
                SourceUpdate(
                    access=SourceAccess.PUBLIC,
                    permissions=frozenset(
                        {SourceOperation.STORE, SourceOperation.VIEW, SourceOperation.MODEL}
                    ),
                ),
                editor,
            )
            await set_source_enabled(session, source.id, True, editor, kind=kind)
        dev_event = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=internal.id,
                records=(
                    SourceImportEvent(
                        external_id="first", revision="version", url=proof_url, published_at=now
                    ),
                ),
            ),
        )
        external_events = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=external.id,
                records=(
                    SourceImportEvent(
                        external_id="analysis",
                        revision="one",
                        url="https://markets.example.test/a",
                        published_at=now - timedelta(days=1),
                        text="Тело источника остаётся отдельно.",
                    ),
                    SourceImportEvent(
                        external_id="old",
                        revision="one",
                        url="https://markets.example.test/old",
                        published_at=now - timedelta(days=15),
                    ),
                ),
            ),
        )
    before = await client.get(_CONTENT + "/inbox")
    assert before.status_code == 200 and before.json() == []
    result = await run_batch(database_sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    assert result.succeeded == 3
    listed = await client.get(_CONTENT + "/inbox")
    assert listed.status_code == 200, listed.text
    development_id = str(dev_event.records[0].revision_id)
    external_id = str(external_events.records[0].revision_id)
    assert [row["id"] for row in listed.json()] == [development_id]
    retired = await client.get(_CONTENT + "/inbox", params={"view": "manual"})
    assert retired.status_code == 422
    assert (await client.get(_CONTENT + "/inbox?view=editorial")).json() == listed.json()
    assert "Тело источника" not in listed.text

    endpoints = _CONTENT + "/from-source"
    openapi = (await client.get("/openapi.json")).json()
    parameters = openapi["paths"][_CONTENT + "/inbox"]["get"]["parameters"]
    assert "view" not in {p["name"] for p in parameters}
    content = openapi["paths"][endpoints]["post"]["requestBody"]["content"]
    attribution = content["application/json"]["schema"]["properties"]["attribution"]
    assert attribution["const"] == attribution["default"] == "link"
    technical_only = {
        "language": "ru",
        "text": "Обновилась версия.",
        "source_revision_id": development_id,
    }
    rejected = await client.post(endpoints, headers=csrf(client), json=technical_only)
    assert rejected.status_code == 422
    news = await client.post(
        endpoints,
        headers=csrf(client),
        json={
            **technical_only,
            "reader_impact": "Редактор может проверить результат обновления без запуска сборки.",
        },
    )
    assert news.status_code == 201, news.text
    assert news.json()["kind"] == "development" and news.json()["source_url"] == proof_url
    assert news.json()["reader_impact"] in news.json()["revisions"][0]["text"]

    revised = "Команда восстановила ссылки. Теперь программа проверяет каждую связь."
    edited_news = await client.patch(
        f"{_CONTENT}/{news.json()['id']}",
        headers=csrf(client),
        json={"language": "ru", "version": news.json()["version"], "text": revised},
    )
    assert edited_news.status_code == 200, edited_news.text
    assert edited_news.json()["revisions"][0]["text"] == revised

    editorial = {
        "language": "en",
        "title": "Comparing liquidity measures",
        "text": "This matters for AELEV because it compares liquidity measures.",
        "source_revision_id": external_id,
    }
    wrong_delivery = await client.post(
        endpoints, headers=csrf(client), json={**editorial, "attribution": "forward"}
    )
    assert wrong_delivery.status_code == 422
    assert "Допустимое значение поля attribution — link" in wrong_delivery.json()["detail"]
    retry_headers = {**csrf(client), "Idempotency-Key": str(uuid4())}
    await accept_screened_candidate(
        client, database_sessions, external_events.records[0].revision_id, external.policy_version
    )
    from_external = await client.post(endpoints, headers=retry_headers, json=editorial)
    assert from_external.status_code == 201, from_external.text
    assert from_external.json()["source_revision_id"] == external_id
    assert from_external.json()["attribution"] == "link"
    assert from_external.json()["revisions"][0]["title"] == editorial["title"]
    assert "Тело источника" not in from_external.text
    async with database_sessions.begin() as session:
        await revoke_source_access(session, external.id)
    denied = await client.post(endpoints, headers=csrf(client), json=editorial)
    assert denied.status_code in {403, 404, 409}
    replay = await client.post(
        endpoints, headers=retry_headers, json={**editorial, "attribution": "link"}
    )
    assert replay.status_code == 201 and replay.json() == from_external.json()
    reused = await client.post(
        endpoints, headers=retry_headers, json={**editorial, "title": "A different title"}
    )
    assert reused.status_code == 409
    assert (await client.get(_CONTENT + "/inbox")).json()[0]["id"] == development_id
    queue = await client.get(_CONTENT + "/external")
    assert queue.status_code == 200
    [unavailable] = queue.json()["items"]
    assert (unavailable["draft_id"], unavailable["state"]) == (
        from_external.json()["id"],
        "source_unavailable",
    )
    assert all(
        unavailable[field] is None
        for field in ("source_revision_id", "url", "source_name", "published_at")
    )
    retained = await client.get(f"{_CONTENT}/{UUID(from_external.json()['id'])}")
    assert (
        retained.status_code == 200 and retained.json()["revisions"][0]["text"] == editorial["text"]
    )


@pytest.mark.postgres
async def test_editorial_upgrade_preserves_existing_queue(postgres_schema: Settings) -> None:
    run_cli(postgres_schema, "alembic", "upgrade", "0006_bearer_sessions")
    probe = ("aelev_media_engine", "enqueue-probe", "--key", "before-editorial-upgrade")
    before = json.loads(run_cli(postgres_schema, *probe))
    run_cli(postgres_schema, "alembic", "upgrade", "head")
    run_cli(postgres_schema, "alembic", "check")
    assert json.loads(run_cli(postgres_schema, *probe)) == {"id": before["id"], "created": False}


@pytest.mark.postgres
async def test_review_upgrade_preserves_existing_draft(postgres_schema: Settings) -> None:
    run_cli(postgres_schema, "alembic", "upgrade", "0007_editorial_drafts")
    actor_id, draft_id, revision_id = uuid4(), uuid4(), uuid4()
    now = utc_now()
    original = "Черновик до обновления."
    password_hash = await hash_password(SecretStr(_OWNER_PASSWORD))
    engine = create_engine(postgres_schema)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("""
                    INSERT INTO actors (id, login, password_hash, enabled, created_at)
                    VALUES (:id, 'owner', :password_hash, true, :created_at)
                """),
                {"id": actor_id, "password_hash": password_hash, "created_at": now},
            )
            await connection.execute(
                text("INSERT INTO actor_roles (actor_id, role) VALUES (:id, 'author')"),
                {"id": actor_id},
            )
            await connection.execute(
                text("""
                    INSERT INTO editorial_drafts
                        (id, owner_id, kind, language, version, request_id,
                         request_fingerprint, created_at)
                    VALUES (:id, :actor_id, 'own', 'ru', 1, :request_id,
                            :fingerprint, :created_at)
                """),
                {
                    "id": draft_id,
                    "actor_id": actor_id,
                    "request_id": uuid4(),
                    "fingerprint": bytes(32),
                    "created_at": now,
                },
            )
            await connection.execute(
                text("""
                    INSERT INTO editorial_draft_revisions
                        (id, draft_id, language, number, text, author_id, created_at)
                    VALUES (:id, :draft_id, 'ru', 1, :text, :actor_id, :created_at)
                """),
                {
                    "id": revision_id,
                    "draft_id": draft_id,
                    "text": original,
                    "actor_id": actor_id,
                    "created_at": now,
                },
            )
    finally:
        await engine.dispose()

    run_cli(postgres_schema, "alembic", "upgrade", "head")
    app = create_app(postgres_schema)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await login(client, "owner", _OWNER_PASSWORD)
        url = f"{_CONTENT}/{draft_id}"
        assert (await client.get("/readyz")).status_code == 200
        response = await client.get(url)
        assert response.status_code == 200, response.text
        saved = response.json()
        assert saved["id"] == str(draft_id) and saved["version"] == 1
        assert saved["revisions"][0]["id"] == str(revision_id)
        assert saved["revisions"][0]["text"] == original
        assert saved["title"] is None and saved["revisions"][0]["title"] is None
        assert saved["revisions"][0]["translation_provider"] is None
        review = await client.get(url + "/review")
        assert review.status_code == 200, review.text
        assert review.json()["decision"] is None
        assert review.json()["stage"] == "original"
        assert review.json()["original_decision"] is None
        engine = create_engine(postgres_schema)
        try:
            async with engine.connect() as connection:
                payload = await connection.scalar(
                    select(Job.payload).where(
                        Job.kind == FACT_CHECK_KIND, Job.idempotency_key == str(revision_id)
                    )
                )
        finally:
            await engine.dispose()
        assert payload == {
            "schema_version": 1,
            "draft_id": str(draft_id),
            "revision_id": str(revision_id),
            "language": "ru",
        }
