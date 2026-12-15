from collections.abc import AsyncIterator, Awaitable, Callable
from uuid import UUID, uuid4

import pytest
from conftest import run_cli
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_inbound import NOW, TICK_SECRET, _tick_headers
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.editorial.review import record_fact_check
from aelev_media_engine.editorial.review_models import CheckVerdict, EditorialReview
from aelev_media_engine.editorial.translation import TranslationRequest, TranslationResult
from aelev_media_engine.editorial.translation_jobs import TRANSLATION_KIND
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import enqueue, utc_now

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("daily_backup_done")]
type Sessions = async_sessionmaker[AsyncSession]
_CONTENT = "/api/v1/content"
_TEXTS = {Language.EN: "Market research.", Language.SR_LATN: "Istraživanje tržišta."}
_ORIGINAL_TEXT = "Исследование рынка."
_REVISED_TEXT = "Новый обзор рынка."


class TranslationFixture:
    provider = "controlled-test-translator"

    def __init__(self) -> None:
        self.requests: list[TranslationRequest] = []
        self.on_translate: Callable[[TranslationRequest], Awaitable[None]] | None = None

    async def translate(self, request: TranslationRequest) -> TranslationResult:
        self.requests.append(request)
        if self.on_translate is not None:
            await self.on_translate(request)
        return TranslationResult(
            target_language=request.target_language,
            text=_TEXTS[request.target_language],
        )


@pytest.fixture
def translator() -> TranslationFixture:
    return TranslationFixture()


@pytest.fixture
async def translation_client(
    migrated_schema: Settings, translator: TranslationFixture
) -> AsyncIterator[AsyncClient]:
    configured = migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)})
    from test_editorial_images import ImageStorageFixture

    app = create_app(
        configured,
        image_storage=ImageStorageFixture(),
        inbound_settings=InboundSettings(tick_secret=SecretStr(TICK_SECRET)),
        translation_provider=translator,
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editor.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        yield client


async def _process(client: AsyncClient) -> int:
    drift = int(utc_now().timestamp()) - int(NOW.timestamp())
    response = await client.post("/internal/tick", headers=_tick_headers(str(uuid4()), drift=drift))
    assert response.status_code == 200, response.text
    assert response.json()["failed"] == 0, response.text
    return int(response.json()["succeeded"])


async def _record_passed(sessions: Sessions, draft_id: UUID, revision_id: UUID) -> None:
    async with sessions.begin() as session:
        await record_fact_check(
            session,
            draft_id=draft_id,
            revision_id=revision_id,
            verdict=CheckVerdict.PASSED,
            findings=[],
        )


async def _accept_original(client: AsyncClient, sessions: Sessions, url: str) -> UUID:
    draft_response = await client.get(url)
    assert draft_response.status_code == 200, draft_response.text
    draft = draft_response.json()
    original_id = next(
        revision["id"]
        for revision in draft["revisions"]
        if revision["language"] == draft["language"]
    )
    await _record_passed(sessions, UUID(draft["id"]), UUID(original_id))
    return await _approve_original(client, url)


async def _approve_original(client: AsyncClient, url: str) -> UUID:
    snapshot_response = await client.get(url + "/review")
    assert snapshot_response.status_code == 200, snapshot_response.text
    snapshot = snapshot_response.json()
    assert snapshot["stage"] == "original"
    accepted = await client.post(
        url + "/review",
        headers=csrf(client),
        json={
            "expected_version": snapshot["version"],
            "expected_review_token": snapshot["review_token"],
            "decision": "accepted",
        },
    )
    assert accepted.status_code == 200, accepted.text
    view = accepted.json()
    assert view["stage"] == "localized"
    assert view["original_decision"]["decision"] == "accepted"
    assert view["decision"] is None
    return UUID(view["original_decision"]["id"])


async def _request_own_release(client: AsyncClient, draft_id: str) -> None:
    from test_editorial_images import _png, _upload

    path = f"/api/v1/content/{draft_id}"
    draft = (await client.get(path)).json()
    if not draft["image"]:
        uploaded = await _upload(client, path, csrf(client), _png("blue"), draft["version"])
        assert uploaded.status_code == 200, uploaded.text
    endpoint = f"/api/v1/approvals/{draft_id}"
    preview = (await client.get(endpoint)).json()
    response = await client.post(
        endpoint, headers=csrf(client), json={"expected_preview_token": preview["preview_token"]}
    )
    assert response.is_success, response.text


async def _jobs_for(sessions: Sessions, draft_id: str) -> list[Job]:
    async with sessions() as session:
        return list(
            await session.scalars(
                select(Job).where(
                    Job.kind == TRANSLATION_KIND, Job.payload["draft_id"].as_string() == draft_id
                )
            )
        )


async def test_signed_tick_writes_selected_translations_only_after_publication_request(
    translation_client: AsyncClient, translator: TranslationFixture, database_sessions: Sessions
) -> None:
    client = translation_client
    created = await client.post(
        _CONTENT,
        headers=csrf(client),
        json={"language": "ru", "text": _ORIGINAL_TEXT},
    )
    assert created.status_code == 201, created.text
    draft = created.json()
    url = f"{_CONTENT}/{draft['id']}"
    assert await _process(client) == 0
    assert translator.requests == []
    assert await _jobs_for(database_sessions, draft["id"]) == []

    approval = await _accept_original(client, database_sessions, url)
    assert await _jobs_for(database_sessions, draft["id"]) == []
    await _request_own_release(client, draft["id"])
    async with database_sessions() as session:
        original_decision = await session.get(EditorialReview, approval)
        assert original_decision is not None and original_decision.draft_version is None
    jobs = await _jobs_for(database_sessions, draft["id"])
    assert len(jobs) == 2 and all(job.state == JobState.QUEUED for job in jobs)
    assert {job.payload["target_language"] for job in jobs} == {"en", "sr-Latn"}
    assert {job.payload["schema_version"] for job in jobs} == {3}
    assert {job.payload["approval_id"] for job in jobs} == {str(approval)}
    assert (await client.get(url)).json()["version"] == 2
    assert await _process(client) == 2
    assert len(translator.requests) == 2
    for received in translator.requests:
        assert received.model_dump() == {
            "source_language": Language.RU,
            "target_language": received.target_language,
            "title": None,
            "text": _ORIGINAL_TEXT,
            "schema_version": 2,
            "prompt_version": "v5",
        }

    ready = (await client.get(url)).json()
    assert ready["id"] == draft["id"]
    versions = {item["language"]: item for item in ready["revisions"]}
    history = await client.get(url + "/edit-history")
    assert history.status_code == 200
    assert history.json() == [{"created_at": versions["ru"]["created_at"], "login": "owner"}]
    original_id = versions["ru"]["id"]
    assert ready["version"] == 4 and versions["ru"]["translation_provider"] is None
    for language, text in _TEXTS.items():
        assert versions[language]["text"] == text
        assert versions[language]["original_revision_id"] == original_id
        assert versions[language]["translation_provider"] == translator.provider

    edited = await client.patch(
        url,
        headers=csrf(client),
        json={
            "version": ready["version"],
            "language": "ru",
            "text": _REVISED_TEXT,
        },
    )
    assert edited.status_code == 200, edited.text
    assert [item["language"] for item in edited.json()["revisions"]] == ["ru"]
    assert len(await _jobs_for(database_sessions, draft["id"])) == 2
    assert await _process(client) == 0
    assert len(translator.requests) == 2
    next_approval = await _accept_original(client, database_sessions, url)
    assert approval != next_approval
    await _request_own_release(client, draft["id"])
    next_jobs = await _jobs_for(database_sessions, draft["id"])
    assert len(next_jobs) == 4
    assert {job.payload["approval_id"] for job in next_jobs if job.state == JobState.QUEUED} == {
        str(next_approval)
    }
    assert await _process(client) == 2

    final = (await client.get(url)).json()
    versions = {item["language"]: item for item in final["revisions"]}
    assert all(not item["stale"] for item in versions.values())
    assert versions["en"]["original_revision_id"] == versions["ru"]["id"] != original_id
    assert [received.text for received in translator.requests[2:]] == [_REVISED_TEXT] * 2

    for language in _TEXTS:
        await _record_passed(database_sessions, UUID(draft["id"]), UUID(versions[language]["id"]))
    snapshot = (await client.get(url + "/review")).json()
    assert snapshot["stage"] == "localized" and snapshot["original_language"] == "ru"
    assert snapshot["decision"] is None
    accepted = await client.post(
        url + "/review",
        headers=csrf(client),
        json={
            "expected_version": snapshot["version"],
            "expected_review_token": snapshot["review_token"],
            "decision": "accepted",
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["draft_id"] == draft["id"]
    assert accepted.json()["original_decision"]["id"] == str(next_approval)
    assert accepted.json()["decision"]["decision"] == "accepted"
    assert len(await _jobs_for(database_sessions, draft["id"])) == 4


async def test_manual_translation_wins_during_provider_call(
    translation_client: AsyncClient, translator: TranslationFixture, database_sessions: Sessions
) -> None:
    client = translation_client
    created = await client.post(
        _CONTENT, headers=csrf(client), json={"language": "ru", "text": "Обновление."}
    )
    assert created.status_code == 201, created.text
    url = f"{_CONTENT}/{created.json()['id']}"
    await _accept_original(client, database_sessions, url)
    await _request_own_release(client, created.json()["id"])

    async def manual_edit(request: TranslationRequest) -> None:
        if request.target_language == Language.EN:
            current = await client.get(url)
            assert current.status_code == 200, current.text
            edited = await client.patch(
                url,
                headers=csrf(client),
                json={
                    "version": current.json()["version"],
                    "language": "en",
                    "text": "Manual English.",
                },
            )
            assert edited.status_code == 200, edited.text

    translator.on_translate = manual_edit
    assert await _process(client) == 2
    revisions = (await client.get(url)).json()["revisions"]
    english = [item for item in revisions if item["language"] == "en"]
    assert len(english) == 1
    assert english[0]["text"] == "Manual English."
    assert english[0]["number"] == 1
    assert english[0]["translation_provider"] is None


async def test_stale_approvals_and_legacy_jobs_finish_without_model_access(
    translation_client: AsyncClient, translator: TranslationFixture, database_sessions: Sessions
) -> None:
    client = translation_client
    created = await client.post(
        _CONTENT, headers=csrf(client), json={"language": "ru", "text": _ORIGINAL_TEXT}
    )
    assert created.status_code == 201, created.text
    draft_id = created.json()["id"]
    url = f"{_CONTENT}/{draft_id}"
    await _accept_original(client, database_sessions, url)
    await _request_own_release(client, draft_id)
    edited = await client.patch(
        url,
        headers=csrf(client),
        json={"version": 2, "language": "ru", "text": "Новый исходный текст."},
    )
    assert edited.status_code == 200, edited.text
    current_original_id = edited.json()["revisions"][0]["id"]
    async with database_sessions.begin() as session:
        await enqueue(
            session,
            kind=TRANSLATION_KIND,
            idempotency_key=f"{current_original_id}:en",
            payload={
                "schema_version": 1,
                "draft_id": draft_id,
                "original_revision_id": current_original_id,
                "target_language": "en",
            },
            now=utc_now(),
        )
    assert await _process(client) == 3
    assert translator.requests == []
    revisions = (await client.get(url)).json()["revisions"]
    assert [item["id"] for item in revisions] == [current_original_id]


async def test_own_post_jobs_require_explicit_approval_after_migration_and_edit(
    translation_client: AsyncClient,
    translator: TranslationFixture,
    database_sessions: Sessions,
    migrated_schema: Settings,
) -> None:
    client = translation_client
    created = await client.post(
        _CONTENT,
        headers=csrf(client),
        json={"language": "ru", "text": _ORIGINAL_TEXT, "author_approved": True},
    )
    assert created.status_code == 201, created.text
    draft_id = created.json()["id"]
    url = f"{_CONTENT}/{draft_id}"
    assert await _jobs_for(database_sessions, draft_id) == []
    old_approval = await _approve_original(client, url)
    # Older versions submitted jobs at original approval, without a publication request.
    revision = created.json()["revisions"][0]["id"]
    async with database_sessions.begin() as session:
        for language in ("en", "sr-Latn"):
            await enqueue(
                session,
                kind=TRANSLATION_KIND,
                idempotency_key=f"v2:{old_approval}:{revision}:{language}",
                payload={
                    "draft_id": draft_id,
                    "original_revision_id": revision,
                    "approval_id": str(old_approval),
                    "target_language": language,
                    "expected_target_revision_id": None,
                    "schema_version": 2,
                },
                now=utc_now(),
            )
    run_cli(migrated_schema, "alembic", "downgrade", "0051_author_approved_own_posts")
    run_cli(migrated_schema, "alembic", "upgrade", "head")
    snapshot = (await client.get(url + "/review")).json()
    assert snapshot["stage"] == "original" and snapshot["original_decision"] is None
    assert await _process(client) == 2
    assert translator.requests == []

    assert await _approve_original(client, url) != old_approval
    await _request_own_release(client, draft_id)
    edited = await client.patch(
        url,
        headers=csrf(client),
        json={"version": 2, "language": "ru", "text": _REVISED_TEXT},
    )
    assert edited.status_code == 200, edited.text
    assert len(await _jobs_for(database_sessions, draft_id)) == 4
    assert await _process(client) == 2
    assert translator.requests == []
    await _approve_original(client, url)
    await _request_own_release(client, draft_id)
    assert await _process(client) == 2
    assert len(translator.requests) == 2
    assert {request.text for request in translator.requests} == {_REVISED_TEXT}


async def test_running_job_cannot_save_after_approved_report_changes(
    translation_client: AsyncClient, translator: TranslationFixture, database_sessions: Sessions
) -> None:
    client = translation_client
    created = await client.post(
        _CONTENT, headers=csrf(client), json={"language": "ru", "text": _ORIGINAL_TEXT}
    )
    assert created.status_code == 201, created.text
    draft = created.json()
    url = f"{_CONTENT}/{draft['id']}"
    await _accept_original(client, database_sessions, url)
    await _request_own_release(client, draft["id"])

    async def replace_report(_request: TranslationRequest) -> None:
        translator.on_translate = None
        await _record_passed(
            database_sessions, UUID(draft["id"]), UUID(draft["revisions"][0]["id"])
        )

    translator.on_translate = replace_report
    assert await _process(client) == 2
    assert len(translator.requests) == 1
    current = (await client.get(url)).json()
    assert current["version"] == 2
    assert [item["id"] for item in current["revisions"]] == [draft["revisions"][0]["id"]]
