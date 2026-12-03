from collections.abc import Awaitable, Callable
from uuid import UUID

import pytest
from conftest import editor_principal
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_editorial_api import editorial_client as editorial_client
from test_editorial_translation import _accept_original
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.editorial.translation import TranslationRequest, TranslationResult
from aelev_media_engine.job_handlers import build_job_handlers
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Principal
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
from aelev_media_engine.worker import run_batch

pytestmark = pytest.mark.postgres
_CONTENT = "/api/v1/content"
_COMMENT = "Для AELEV полезна связь между показателями ликвидности."
_SOURCE_URL = "https://news.example.test/posts/original"
_SOURCE_BODY = "Полный текст публикации автора источника."
_SOURCE_TITLE = "Заголовок публикации источника"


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
    prepared = await run_batch(sessions, build_job_handlers(None))
    assert prepared.succeeded == 1
    await _set_permissions(sessions, source_id, editor, model=current_model)

    created = await client.post(
        _CONTENT + "/from-source",
        headers=csrf(client),
        json={"language": "ru", "text": _COMMENT, "source_revision_id": str(revision_id)},
    )
    assert created.status_code == 201, created.text
    url = f"{_CONTENT}/{created.json()['id']}"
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
    draft = (await editorial_client.get(draft_url)).json()
    assert [revision["language"] for revision in draft["revisions"]] == ["ru"]


@pytest.mark.parametrize("revoke_during_request", [False, True])
async def test_translation_payload_and_revocation_before_saving(
    editorial_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    revoke_during_request: bool,
) -> None:
    draft_url, source_id, editor = await _sourced_draft(
        editorial_client, database_sessions, observed_model=True, current_model=True
    )

    async def revoke_model() -> None:
        await _set_permissions(database_sessions, source_id, editor, model=False)

    provider = _Provider(revoke_model if revoke_during_request else None)
    result = await run_batch(database_sessions, build_job_handlers(provider))
    assert result.succeeded == 2
    assert len(provider.requests) == (1 if revoke_during_request else 2)
    for request in provider.requests:
        assert request.model_dump(mode="json") == {
            "source_language": "ru",
            "target_language": request.target_language.value,
            "text": _COMMENT,
            "schema_version": 1,
            "prompt_version": "v1",
        }
    draft = (await editorial_client.get(draft_url)).json()
    languages = {revision["language"] for revision in draft["revisions"]}
    assert languages == ({"ru"} if revoke_during_request else {"ru", "en", "sr-Latn"})


async def test_translation_of_manual_link_contains_only_editorial_comment(
    editorial_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    await create_owner(editorial_client)
    await login(editorial_client, "owner", _OWNER_PASSWORD)
    created = await editorial_client.post(
        _CONTENT + "/external",
        headers=csrf(editorial_client),
        json={"url": _SOURCE_URL, "language": "ru", "text": _COMMENT, "source_name": _SOURCE_TITLE},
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
