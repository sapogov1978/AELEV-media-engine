import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from uuid import NAMESPACE_OID, UUID, uuid5

import pytest
from conftest import accept_screened_candidate, editor_principal
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_editorial_api import editorial_client as editorial_client
from test_editorial_translation import _accept_original
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.editorial.translation import (
    TranslationRequest,
    TranslationResult,
    build_translation_handler,
)
from aelev_media_engine.editorial.translation_jobs import TRANSLATION_KIND
from aelev_media_engine.job_handlers import build_job_handlers
from aelev_media_engine.job_models import Job, JobAttempt, JobState
from aelev_media_engine.jobs import Lease, claim_next, utc_now
from aelev_media_engine.security.access import Principal
from aelev_media_engine.security.models import SecurityAudit
from aelev_media_engine.sources.models import SourceRevision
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
from aelev_media_engine.worker import LostLease, run_batch

pytestmark = pytest.mark.postgres
_CONTENT = "/api/v1/content"
_COMMENT = "Для AELEV полезна связь между показателями ликвидности."
_SOURCE_URL = "https://news.example.test/posts/original"
_SOURCE_BODY = "Полный текст публикации автора источника."
_SOURCE_TITLE = "Заголовок публикации источника"
_MODEL_ADMISSION_ACTION = "translation.model_admitted"


class _Provider:
    provider = "source-policy-test"

    def __init__(self, on_request: Callable[[], Awaitable[None]] | None = None) -> None:
        self.requests: list[TranslationRequest] = []
        self.on_request = on_request

    async def translate(self, request: TranslationRequest) -> TranslationResult:
        self.requests.append(request)
        if self.on_request is not None:
            await self.on_request()
        return TranslationResult(target_language=request.target_language, text="Localized comment.")


def _permissions(model: bool) -> frozenset[SourceOperation]:
    operations = {SourceOperation.STORE}
    if model:
        operations.add(SourceOperation.MODEL)
    return frozenset(operations)


async def _set_permissions(
    sessions: async_sessionmaker[AsyncSession],
    source_id: UUID,
    editor: Principal,
    *,
    model: bool,
) -> None:
    async with sessions.begin() as session:
        await update_source(
            session, source_id, SourceUpdate(permissions=_permissions(model)), editor
        )


async def _admissions(sessions: async_sessionmaker[AsyncSession]) -> set[UUID]:
    async with sessions() as session:
        statement = select(SecurityAudit.subject_id).where(
            SecurityAudit.action == _MODEL_ADMISSION_ACTION
        )
        rows = (await session.scalars(statement)).all()
        subjects = set(rows)
        assert len(subjects) == len(rows)
        attempts = await session.scalars(select(JobAttempt.lease_token))
        assert subjects <= {
            uuid5(NAMESPACE_OID, f"{_MODEL_ADMISSION_ACTION}:{token}") for token in attempts
        }
        return subjects


async def _sourced_draft(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    *,
    observed_model: bool,
    current_model: bool,
) -> tuple[str, UUID, Principal]:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(client, sessions)
    async with sessions.begin() as session:
        source = await register_source(
            session,
            SourceDraft(
                adapter="rss",
                url="https://news.example.test/feed",
                external_id="news-feed",
                display_name="News Feed",
            ),
            principal=editor,
        )
        await update_source(
            session,
            source.id,
            SourceUpdate(access=SourceAccess.PUBLIC, permissions=_permissions(observed_model)),
            editor,
        )
        await set_source_enabled(session, source.id, True, editor, kind=SourceKind.EXTERNAL)
        imported = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(
                    SourceImportEvent(
                        external_id="post-1",
                        revision="1",
                        url=_SOURCE_URL,
                        published_at=utc_now(),
                        title=_SOURCE_TITLE,
                        text=_SOURCE_BODY,
                    ),
                ),
            ),
        )
        revision_id = imported.records[0].revision_id
        assert (
            await session.scalar(
                select(SourceRevision.text).where(SourceRevision.id == revision_id)
            )
            == _SOURCE_BODY
        )
        source_id = source.id
        source_policy = source.policy_version
    prepared = await run_batch(sessions, build_job_handlers(None))
    assert prepared.succeeded == 1
    data = {"language": "ru", "text": _COMMENT, "material_language": "en"}
    if observed_model:
        await accept_screened_candidate(client, sessions, revision_id, source_policy)
        created = await client.post(
            _CONTENT + "/from-source",
            headers=csrf(client),
            json={**data, "source_revision_id": str(revision_id)},
        )
    else:
        # Воспроизводим черновик, сохранённый до отмены ручного разбора.
        created = await client.post(
            _CONTENT + "/external",
            headers=csrf(client),
            json={**data, "url": _SOURCE_URL, "source_name": "News Feed"},
        )
    assert created.status_code == 201, created.text
    if not observed_model:
        async with sessions.begin() as session:
            old = await session.get_one(Draft, UUID(created.json()["id"]))
            old.source_revision_id = revision_id
            old.published_at = (await session.get_one(SourceRevision, revision_id)).published_at
    url = f"{_CONTENT}/{created.json()['id']}"
    await _set_permissions(sessions, source_id, editor, model=current_model)
    await _accept_original(client, sessions, url)
    return url, source_id, editor


@pytest.mark.parametrize(("observed_model", "current_model"), [(False, True), (True, False)])
async def test_translation_requires_observed_and_current_source_model_permission(
    editorial_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    observed_model: bool,
    current_model: bool,
) -> None:
    draft_url, _, _ = await _sourced_draft(
        editorial_client,
        database_sessions,
        observed_model=observed_model,
        current_model=current_model,
    )
    provider = _Provider()
    result = await run_batch(database_sessions, build_job_handlers(provider))
    assert result.succeeded == 2
    assert provider.requests == []
    assert await _admissions(database_sessions) == set()
    draft = (await editorial_client.get(draft_url)).json()
    assert [revision["language"] for revision in draft["revisions"]] == ["ru"]


@pytest.mark.parametrize("during_request", ["unchanged", "revoke", "regrant"])
async def test_translation_payload_and_revocation_before_saving(
    editorial_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    during_request: str,
) -> None:
    draft_url, source_id, editor = await _sourced_draft(
        editorial_client, database_sessions, observed_model=True, current_model=True
    )

    async def check_admission() -> None:
        assert len(await _admissions(database_sessions)) == len(provider.requests)
        if len(provider.requests) == 1 and during_request in {"revoke", "regrant"}:
            await _set_permissions(database_sessions, source_id, editor, model=False)
            if during_request == "regrant":
                await _set_permissions(database_sessions, source_id, editor, model=True)

    provider = _Provider(check_admission)
    result = await run_batch(database_sessions, build_job_handlers(provider))
    assert result.succeeded == (1 if during_request == "regrant" else 2)
    assert result.failed == (1 if during_request == "regrant" else 0)
    assert len(provider.requests) == (1 if during_request == "revoke" else 2)
    for request in provider.requests:
        assert request.model_dump(mode="json") == {
            "source_language": "ru",
            "target_language": request.target_language.value,
            "title": None,
            "text": _COMMENT,
            "schema_version": 2,
            "prompt_version": "v5",
        }
    draft = (await editorial_client.get(draft_url)).json()
    languages = {revision["language"] for revision in draft["revisions"]}
    expected = {"ru", "en", "sr-Latn"}
    if during_request == "regrant":
        expected = {"ru", provider.requests[1].target_language.value}
    elif during_request == "revoke":
        expected = {"ru"}
    assert languages == expected

    if during_request == "regrant":
        next_batch_at = utc_now() + timedelta(seconds=5)
        continued = await run_batch(
            database_sessions, build_job_handlers(provider), clock=lambda: next_batch_at
        )
        assert continued.succeeded == 1
        assert provider.requests[2] == provider.requests[0]
        assert len(await _admissions(database_sessions)) == 3
        draft = (await editorial_client.get(draft_url)).json()
        assert {revision["language"] for revision in draft["revisions"]} == {"ru", "en", "sr-Latn"}


async def test_translation_waits_for_revocation_started_before_admission(
    editorial_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    _, source_id, editor = await _sourced_draft(
        editorial_client, database_sessions, observed_model=True, current_model=True
    )
    provider = _Provider()
    async with database_sessions.begin() as writer:
        await update_source(
            writer, source_id, SourceUpdate(permissions=_permissions(False)), editor
        )
        work = asyncio.create_task(run_batch(database_sessions, build_job_handlers(provider)))
        async with asyncio.timeout(5), database_sessions() as observer:
            claimed = (
                select(Job.id)
                .where(Job.kind == TRANSLATION_KIND, Job.state == JobState.RUNNING)
                .limit(1)
            )
            while await observer.scalar(claimed) is None:
                await asyncio.sleep(0.01)
        assert not work.done()
    result = await asyncio.wait_for(work, 5)
    assert result.succeeded == 2
    assert provider.requests == []
    assert await _admissions(database_sessions) == set()


async def test_current_lease_admits_one_model_request_and_expired_lease_admits_none(
    editorial_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    await _sourced_draft(
        editorial_client, database_sessions, observed_model=True, current_model=True
    )
    provider = _Provider()
    handler = build_translation_handler(provider)
    async with database_sessions.begin() as session:
        expired = await claim_next(
            session, now=utc_now(), lease_for=timedelta(microseconds=1), kinds=(TRANSLATION_KIND,)
        )
    assert isinstance(expired, Lease)
    with pytest.raises(LostLease):
        await handler.prepare(database_sessions, expired)
    assert provider.requests == []
    assert await _admissions(database_sessions) == set()

    async with database_sessions.begin() as session:
        live = await claim_next(
            session, now=utc_now(), lease_for=timedelta(minutes=1), kinds=(TRANSLATION_KIND,)
        )
    assert isinstance(live, Lease)
    await handler.prepare(database_sessions, live)
    with pytest.raises(LostLease):
        await handler.prepare(database_sessions, live)
    assert len(provider.requests) == 1
    assert await _admissions(database_sessions) == {
        uuid5(NAMESPACE_OID, f"{_MODEL_ADMISSION_ACTION}:{live.token}")
    }


async def test_translation_of_manual_link_contains_only_editorial_comment(
    editorial_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    await create_owner(editorial_client)
    await login(editorial_client, "owner", _OWNER_PASSWORD)
    created = await editorial_client.post(
        _CONTENT + "/external",
        headers=csrf(editorial_client),
        json={
            "url": _SOURCE_URL,
            "language": "ru",
            "text": _COMMENT,
            "source_name": _SOURCE_TITLE,
            "material_language": "en",
        },
    )
    assert created.status_code == 201, created.text
    await _accept_original(
        editorial_client, database_sessions, f"{_CONTENT}/{created.json()['id']}"
    )
    provider = _Provider()
    result = await run_batch(database_sessions, build_job_handlers(provider))
    assert result.succeeded == 2
    assert [request.text for request in provider.requests] == [_COMMENT, _COMMENT]
    assert all(
        name not in request.model_dump_json()
        for name in (_SOURCE_URL, _SOURCE_TITLE)
        for request in provider.requests
    )
