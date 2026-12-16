import asyncio
from uuid import UUID, uuid4

import pytest
from conftest import run_cli
from httpx import AsyncClient
from sqlalchemy import func, select
from test_editorial_api import _editorial_token
from test_editorial_translation import _accept_original
from test_own_release_translations import ReleaseFixture, _prepare_post
from test_own_release_translations import release_client as release_client
from test_publication_targets import Sessions, _choose
from test_security_api import csrf

from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.editorial.review_models import EditorialReview
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.external_planning import queue_external
from aelev_media_engine.publication.models import ExternalPublicationPlan
from aelev_media_engine.security.models import SecurityAudit

pytestmark = pytest.mark.postgres
_CONTENT = "/api/v1/content"


async def _own_list(client: AsyncClient, **params: str | int) -> list[str]:
    result = await client.get(_CONTENT, params={"source_group": "own", **params})
    assert result.is_success, result.text
    return [item["id"] for item in result.json()]


async def test_own_draft_removal_checks_role_version_and_lock_and_hides_all_reads(
    release_client: ReleaseFixture, database_sessions: Sessions, migrated_schema: Settings
) -> None:
    client, _, _ = release_client
    operator = await _editorial_token(client, "queue-operator", "operator")
    editor = await _editorial_token(client, "review-editor", "editor")
    headers = csrf(client) | {"Idempotency-Key": str(uuid4())}
    post = {"language": "ru", "title": "Проверка", "text": "Текст черновика."}
    created = await client.post(_CONTENT, headers=headers, json=post)
    assert created.status_code == 201, created.text
    draft_id = created.json()["id"]
    path = f"{_CONTENT}/{draft_id}"
    params = {"version": 1}
    assert (await client.delete(path, params=params, headers=operator)).status_code == 403
    assert (await client.delete(path, params={"version": 2}, headers=editor)).status_code == 409
    workspace = str(uuid4())
    claim = await client.put(
        path + "/review-session", headers=editor, json={"workspace_id": workspace}
    )
    assert claim.json()["acquired"]
    assert (await client.delete(path, params=params, headers=csrf(client))).status_code == 409
    # The reviewing editor can delete. Two concurrent submissions have the same result.
    results = await asyncio.gather(
        client.delete(path, params=params, headers=editor),
        client.delete(path, params=params, headers=editor),
    )
    assert [response.status_code for response in results] == [204, 204]
    for query in ({}, {"release_approved": "false"}, {"archived": "true"}):
        assert draft_id not in await _own_list(client, **query)
    for link in (
        path,
        path + "/review",
        path + "/edit-history",
        path + "/image",
        f"/api/v1/approvals/{draft_id}",
    ):
        assert (await client.get(link)).status_code == 404, link
    assert (await client.post(path + "/fact-check", headers=csrf(client))).status_code == 404
    assert not (
        await client.get(_CONTENT + "/review-sessions", params={"draft_id": draft_id})
    ).json()
    assert (await client.post(_CONTENT, headers=headers, json=post)).status_code == 409
    with pytest.raises(AssertionError, match="Откат сделает удалённые черновики доступными"):
        run_cli(migrated_schema, "alembic", "downgrade", "0064_own_release_requests")
    async with database_sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(SecurityAudit)
                .where(
                    SecurityAudit.action == "editorial.draft_deleted",
                    SecurityAudit.subject_id == UUID(draft_id),
                )
            )
            == 1
        )


async def test_pending_release_leaves_own_drafts_and_stale_request_does_not_hide_edits(
    release_client: ReleaseFixture, database_sessions: Sessions
) -> None:
    client, _, _ = release_client
    older = await client.post(
        _CONTENT, headers=csrf(client), json={"language": "ru", "text": "Предыдущий черновик."}
    )
    assert older.status_code == 201, older.text
    older_id = older.json()["id"]
    draft_id = await _prepare_post(client, database_sessions)
    path = f"{_CONTENT}/{draft_id}"
    release = f"/api/v1/approvals/{draft_id}"
    preview = (await client.get(release)).json()
    submitted = await client.post(
        release, headers=csrf(client), json={"expected_preview_token": preview["preview_token"]}
    )
    assert submitted.is_success and "publish_now" in submitted.json()
    draft = (await client.get(path)).json()
    assert draft["has_release_approval"]
    assert await _own_list(client, release_approved="false", limit=1) == [older_id]
    assert await _own_list(client, release_approved="false", limit=1, offset=1) == []
    assert draft_id in await _own_list(client, release_approved="true")
    assert (
        await client.delete(path, params={"version": draft["version"]}, headers=csrf(client))
    ).status_code == 409
    edited = await client.patch(
        path,
        headers=csrf(client),
        json={
            "version": draft["version"],
            "language": "ru",
            "text": "Новый исходный текст.",
        },
    )
    assert edited.is_success, edited.text
    assert not edited.json()["has_release_approval"]
    assert draft_id in await _own_list(client, release_approved="false", limit=1)
    assert await _own_list(client, release_approved="false", limit=1, offset=1) == [older_id]
    assert draft_id not in await _own_list(client, release_approved="true")
    assert (
        await client.delete(
            path, params={"version": edited.json()["version"]}, headers=csrf(client)
        )
    ).status_code == 204


async def test_delete_preserves_started_own_publication(
    release_client: ReleaseFixture, database_sessions: Sessions
) -> None:
    client, _, publisher = release_client
    draft_id = await _prepare_post(client, database_sessions)
    path = f"{_CONTENT}/{draft_id}"
    draft = (await client.get(path)).json()
    changed = await client.put(
        path + "/release-languages",
        headers=csrf(client),
        json={
            "version": draft["version"],
            "languages": ["ru"],
        },
    )
    assert changed.is_success, changed.text
    preview = await _choose(client, draft_id, 0, ["Площадка"])
    release = f"/api/v1/approvals/{draft_id}"
    sent = await client.post(
        release,
        headers=csrf(client),
        json={
            "expected_preview_token": preview["preview_token"],
            "publish_now": True,
        },
    )
    assert sent.is_success and len(publisher.sent) == 1, sent.text
    assert (
        await client.delete(
            path, headers=csrf(client), params={"version": changed.json()["version"]}
        )
    ).status_code == 409
    assert (await client.get(release)).json()["approval"]["id"] == sent.json()["id"]
    assert (await client.get(path)).status_code == 200


async def test_release_and_delete_are_serialized(
    release_client: ReleaseFixture, database_sessions: Sessions
) -> None:
    client, _, _ = release_client
    draft_id = await _prepare_post(client, database_sessions)
    path = f"{_CONTENT}/{draft_id}"
    release = f"/api/v1/approvals/{draft_id}"
    preview = (await client.get(release)).json()
    requested, removed = await asyncio.gather(
        client.post(
            release, headers=csrf(client), json={"expected_preview_token": preview["preview_token"]}
        ),
        client.delete(path, headers=csrf(client), params={"version": preview["draft_version"]}),
    )
    assert (requested.status_code, removed.status_code) in {(200, 409), (404, 204)}
    assert (await client.get(path)).status_code == (200 if requested.is_success else 404)


async def test_external_draft_deletion_releases_plan_after_original_approval(
    release_client: ReleaseFixture, database_sessions: Sessions
) -> None:
    client, _, _ = release_client
    created = await client.post(
        _CONTENT + "/external",
        headers=csrf(client),
        json={
            "language": "ru",
            "material_language": "en",
            "text": "Комментарий редакции.",
            "url": "https://source.example/post",
            "published_at": utc_now().isoformat(),
        },
    )
    assert created.status_code == 201, created.text
    draft_id = UUID(created.json()["id"])
    path = f"{_CONTENT}/{draft_id}"
    review_id = await _accept_original(client, database_sessions, path)
    async with database_sessions.begin() as session:
        draft = await session.get_one(Draft, draft_id)
        original = await session.get_one(EditorialReview, review_id)
        assert await queue_external(session, draft, original, utc_now()) is not None
    operator = await _editorial_token(client, "inbox-reader", "operator")
    editor = await _editorial_token(client, "inbox-editor", "editor")
    assert not (await client.get(path, headers=operator)).json()["can_delete"]
    for headers, expected in ((operator, False), (editor, True)):
        [row] = (
            await client.get(_CONTENT, params={"source_group": "external"}, headers=headers)
        ).json()
        assert row["can_delete"] is expected
    params = {"version": (await client.get(path)).json()["version"]}
    assert (await client.delete(path, params=params, headers=operator)).status_code == 403
    assert (await client.delete(path, params=params, headers=editor)).status_code == 204
    assert (await client.get(path)).status_code == 404
    assert (await client.get(_CONTENT, params={"source_group": "external"})).json() == []
    async with database_sessions() as session:
        assert await session.get(ExternalPublicationPlan, draft_id) is None
        assert await session.get(EditorialReview, review_id) is not None
