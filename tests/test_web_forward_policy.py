from datetime import timedelta
from uuid import UUID

import pytest
from conftest import editor_principal
from httpx import AsyncClient
from sqlalchemy import select
from test_editorial_bot_ingress import _INBOX, _origin
from test_editorial_bot_ingress import editorial_bot_client as editorial_bot_client
from test_editorial_images import ImageStorageFixture, _png
from test_editorial_images import editor as editor
from test_editorial_images import image_storage as image_storage
from test_forward_preparation import _TEXT, _URL, _widget
from test_publication_targets import Sessions
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.editorial import material_probe, original_photo
from aelev_media_engine.editorial.fact_check_jobs import FACT_CHECK_KIND
from aelev_media_engine.editorial.model_admission import ModelAdmission
from aelev_media_engine.editorial_bot.forward_preparation import (
    FORWARD_PREPARATION_KIND,
    ForwardCommentRequest,
    ForwardCommentResult,
    build_forward_preparation_handler,
)
from aelev_media_engine.editorial_bot.intake import accept_forwarded_post
from aelev_media_engine.editorial_bot.models import ForwardedPost
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Principal
from aelev_media_engine.sources.schemas import (
    SourceAccess,
    SourceDraft,
    SourceKind,
    SourceOperation,
    SourceUpdate,
)
from aelev_media_engine.sources.service import register_source, set_source_enabled, update_source
from aelev_media_engine.worker import run_batch

pytestmark = pytest.mark.postgres
_VIEW = frozenset({SourceOperation.VIEW})
_STORE = _VIEW | {SourceOperation.STORE}


async def _register_channel(
    sessions: Sessions, principal: Principal, permissions: frozenset[SourceOperation]
) -> UUID:
    async with sessions.begin() as session:
        source = await register_source(
            session,
            SourceDraft(
                adapter="telegram",
                url="https://t.me/markets",
                external_id="@markets",
                display_name="Рынки",
            ),
            principal=principal,
        )
        await update_source(
            session,
            source.id,
            SourceUpdate(access=SourceAccess.PUBLIC, permissions=permissions),
            principal,
        )
        await set_source_enabled(session, source.id, True, principal, kind=SourceKind.EXTERNAL)
        return source.id


@pytest.mark.parametrize("workflow", ["prepare", "forbidden", "date_changed"])
async def test_verified_web_link_runs_through_the_forward_worker(
    editorial_bot_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    workflow: str,
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    principal = await editor_principal(client, database_sessions)
    permissions = _STORE if workflow == "forbidden" else _STORE | {SourceOperation.MODEL}
    await _register_channel(database_sessions, principal, permissions)
    published = utc_now().replace(microsecond=0) - timedelta(minutes=1)
    actual = published
    reads: list[str] = []

    async def page(url: str) -> str:
        reads.append(url)
        assert url == f"{_URL}?embed=1"
        return _widget(187, actual, _TEXT)

    monkeypatch.setattr(material_probe, "fetch_material_page", page)
    raw = await client.post(
        _INBOX, headers=csrf(client), json={"url": "https://t.me/s/Markets/187?single"}
    )
    assert raw.status_code == 202, raw.text
    post_id = UUID(raw.json()["id"])
    assert raw.json()["status"] == "queued" and raw.json()["url"] == _URL
    async with database_sessions() as session:
        post = await session.get_one(ForwardedPost, post_id)
        assert post.delivery_id is post.origin_chat_id is post.origin_message_id is None
        assert post.published_at == published
    if workflow == "date_changed":
        actual += timedelta(seconds=1)

    calls: list[ForwardCommentRequest] = []

    class Provider:
        async def propose_forward_comment(
            self, request: ForwardCommentRequest, admit: ModelAdmission
        ) -> ForwardCommentResult:
            assert await admit()
            calls.append(request)
            return ForwardCommentResult(
                title="Как проверить торговую стратегию",
                text="Связь подтверждают испытания на разных участках рынка.",
                evidence_excerpt="отделить устойчивый эффект от удачного совпадения",
            )

    result = await run_batch(
        database_sessions, {FORWARD_PREPARATION_KIND: build_forward_preparation_handler(Provider())}
    )
    assert result.claimed == 1 and result.succeeded == 1 and result.failed == 0
    [item] = (await client.get(_INBOX)).json()
    if workflow == "prepare":
        assert item["status"] == "ready" and item["draft_id"]
        assert len(calls) == 1 and calls[0].source_url == _URL and calls[0].text == _TEXT
        draft = await client.get(f"/api/v1/content/{item['draft_id']}")
        assert draft.status_code == 200 and draft.json()["source_url"] == _URL
        async with database_sessions() as session:
            job = await session.scalar(select(Job).where(Job.kind == FACT_CHECK_KIND))
            assert job is not None and job.payload["draft_id"] == item["draft_id"]
    else:
        assert item["status"] == ("blocked" if workflow == "forbidden" else "unavailable")
        assert not calls and item["draft_id"] is None
    assert len(reads) == (1 if workflow == "forbidden" else 2)


@pytest.mark.parametrize("intake", ["web", "bot"])
async def test_import_forwarded_original_photo_respects_store_access(
    editor: AsyncClient,
    image_storage: ImageStorageFixture,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    intake: str,
) -> None:
    principal = await editor_principal(editor, database_sessions)
    source_id = await _register_channel(database_sessions, principal, _VIEW)
    published = utc_now().replace(microsecond=0) - timedelta(minutes=1)
    expected_photo = _png("blue")
    fetched: list[str] = []

    async def page(url: str) -> str:
        assert url == f"{_URL}?embed=1"
        return _widget(187, published, _TEXT)

    async def photo(url: str) -> tuple[bytes, str]:
        fetched.append(url)
        return expected_photo, "image/png"

    monkeypatch.setattr(material_probe, "fetch_material_page", page)
    monkeypatch.setattr(original_photo, "read_original_photo", photo)
    if intake == "web":
        created = await editor.post(_INBOX, headers=csrf(editor), json={"url": _URL})
        assert created.status_code == 202, created.text
        post_id = UUID(created.json()["id"])
    else:
        async with database_sessions.begin() as session:
            post = await accept_forwarded_post(
                session, principal, 700, _origin(published), now=utc_now()
            )
            assert post is not None
            post_id = post.id
    prepared = await editor.post(
        f"{_INBOX}/{post_id}/draft",
        headers=csrf(editor),
        json={"language": "ru", "text": "Комментарий к источнику.", "material_language": "ru"},
    )
    assert prepared.status_code == 201 and prepared.json()["image"] is None
    draft = prepared.json()
    path = f"/api/v1/content/{draft['id']}/image/original"
    denied = await editor.post(path, headers=csrf(editor), params={"version": draft["version"]})
    assert denied.status_code == 403, denied.text
    assert not fetched and image_storage.puts == 0
    async with database_sessions.begin() as session:
        await update_source(session, source_id, SourceUpdate(permissions=_STORE), principal)
    allowed = await editor.post(path, headers=csrf(editor), params={"version": draft["version"]})
    assert allowed.status_code == 200, allowed.text
    assert fetched == [_URL] and image_storage.puts == 1
    replay = await editor.post(path, headers=csrf(editor), params={"version": draft["version"]})
    assert replay.status_code == 200 and replay.json() == allowed.json()
    assert fetched == [_URL, _URL] and image_storage.puts == 1
    revision = await editor.patch(
        f"/api/v1/content/{draft['id']}",
        headers=csrf(editor),
        json={"language": "ru", "text": "Новый комментарий.", "version": allowed.json()["version"]},
    )
    assert revision.status_code == 200, revision.text
    stale = await editor.post(path, headers=csrf(editor), params={"version": draft["version"]})
    assert stale.status_code == 409 and fetched == [_URL, _URL]
