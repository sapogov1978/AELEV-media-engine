import asyncio
from datetime import timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from conftest import editor_principal, run_cli
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_editorial_api import _author
from test_editorial_api import editorial_client as editorial_client
from test_editorial_images import ImageStorageFixture, _png, _upload
from test_editorial_translation import _accept_original, _record_passed
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.editorial.review_models import EditorialReview
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import approval
from aelev_media_engine.publication.automatic_content import publication_source
from aelev_media_engine.publication.models import (
    ManualDeliveryAttempt,
    Platform,
    PublicationApproval,
)
from aelev_media_engine.publication.schemas import PublicationSource
from aelev_media_engine.security.access import Principal
from aelev_media_engine.security.models import SecurityAudit
from aelev_media_engine.sources.models import SourceRevision
from aelev_media_engine.sources.schemas import (
    SourceAccess,
    SourceDraft,
    SourceImportBatch,
    SourceImportEvent,
    SourceKind,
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

pytestmark = pytest.mark.postgres
type Sessions = async_sessionmaker[AsyncSession]
_CHANNELS = "/api/v1/channels"
_CONTENT = "/api/v1/content"
_APPROVALS = "/api/v1/approvals"
_PAUSE = "/api/v1/distribution/pause"
_LANGUAGES = {"ru", "en", "sr-Latn"}


def _platform(name: str, slug: str) -> dict[str, Any]:
    return {
        "name": name,
        "destinations": [
            {"language": language, "url": f"https://{slug}.test/{language}"}
            for language in sorted(_LANGUAGES)
        ],
    }


async def _register(client: AsyncClient, data: dict[str, Any]) -> dict[str, Any]:
    result = await client.post(_CHANNELS, headers=csrf(client), json=data)
    assert result.status_code == 201, result.text
    return cast(dict[str, Any], result.json())


async def _new_draft(client: AsyncClient, text: str) -> str:
    response = await client.post(
        _CONTENT, headers=csrf(client), json={"language": "ru", "title": "Заголовок", "text": text}
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _approve_texts(client: AsyncClient, sessions: Sessions, draft_id: str) -> dict[str, Any]:
    url = f"{_CONTENT}/{draft_id}"
    await _accept_original(client, sessions, url)
    current = (await client.get(url)).json()
    for language in current["release_languages"]:
        if language == current["language"]:
            continue
        result = await client.patch(
            url,
            headers=csrf(client),
            json={
                "version": current["version"],
                "language": language,
                "title": f"Headline {language}",
                "text": f"Editorial text {language}",
            },
        )
        assert result.status_code == 200, result.text
        current = result.json()
        revision = next(item for item in current["revisions"] if item["language"] == language)
        await _record_passed(sessions, UUID(draft_id), UUID(revision["id"]))
    return await _accept_localized(client, url)


async def _accept_localized(client: AsyncClient, url: str) -> dict[str, Any]:
    review_path = f"{url}/review"
    review = (await client.get(review_path)).json()
    assert review["stage"] == "localized" and review["decision"] is None
    response = await client.post(
        review_path,
        headers=csrf(client),
        json={
            "decision": "accepted",
            "expected_version": review["version"],
            "expected_review_token": review["review_token"],
        },
    )
    assert response.status_code == 200, response.text
    return cast(dict[str, Any], response.json())


async def _choose(
    client: AsyncClient, draft_id: str, version: int, platform_names: list[str]
) -> dict[str, Any]:
    result = await client.put(
        f"{_APPROVALS}/{draft_id}/destinations",
        headers=csrf(client),
        json={"expected_version": version, "platform_names": platform_names},
    )
    assert result.status_code == 200, result.text
    return cast(dict[str, Any], result.json())


async def _confirm(client: AsyncClient, draft_id: str, token: str) -> dict[str, Any]:
    result = await client.post(
        f"{_APPROVALS}/{draft_id}", headers=csrf(client), json={"expected_preview_token": token}
    )
    assert result.status_code == 200, result.text
    return cast(dict[str, Any], result.json())


async def test_replacing_original_blocks_release_until_approved_again(
    editorial_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, _platform("Редакционная площадка", "editorial"))
    original_url = "https://t.me/testmarket/42"
    substituted_url = "https://t.me/testmarket/43"
    created = await client.post(
        f"{_CONTENT}/external",
        headers=csrf(client),
        json={
            "language": "ru",
            "material_language": "en",
            "text": "Почему имеет смысл сохранять результаты проверки гипотез.",
            "url": original_url,
        },
    )
    assert created.status_code == 201, created.text
    draft_id = created.json()["id"]
    tags = ["#SignalDetection", "#Validation"]
    selected = await client.put(
        f"{_CONTENT}/{draft_id}/tags",
        headers=csrf(client),
        json={"version": created.json()["version"], "tags": tags},
    )
    assert selected.status_code == 200, selected.text
    await _approve_texts(client, database_sessions, draft_id)
    preview = await _choose(client, draft_id, 0, [platform["name"]])
    assert preview["source"] == {"url": original_url, "attribution": "link"}
    assert preview["tags"] == tags
    approved = await _confirm(client, draft_id, preview["preview_token"])
    path = f"{_APPROVALS}/{draft_id}"
    target_id = approved["targets"][0]["destination_id"]
    manual_url = f"/api/v1/distribution/{draft_id}/destinations/{target_id}/manual"
    package = (await client.get(manual_url)).json()
    assert package["source_url"] == original_url
    assert package["text"].splitlines()[-1] == " ".join(tags)

    async with database_sessions.begin() as session:
        await session.execute(
            update(Draft).where(Draft.id == UUID(draft_id)).values(source_url=substituted_url)
        )

    changed = (await client.get(path)).json()
    assert changed["draft_version"] == preview["draft_version"]
    assert changed["source"] == {"url": substituted_url, "attribution": "link"}
    assert changed["approval"]["current"] is False
    assert (await client.get(manual_url)).status_code == 409
    rejected = await client.post(
        path, headers=csrf(client), json={"expected_preview_token": preview["preview_token"]}
    )
    assert rejected.status_code == 409
    assert "источник" in rejected.json()["detail"]

    renewed = await _confirm(client, draft_id, changed["preview_token"])
    assert renewed["id"] != approved["id"]
    assert (await client.get(manual_url)).json()["source_url"] == substituted_url


async def test_manual_publication_requires_current_approval_and_respects_pause(
    editorial_client: AsyncClient, database_sessions: Sessions, migrated_schema: Settings
) -> None:
    client = editorial_client
    assert (await client.get(_PAUSE)).status_code == 401
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    author = await _author(client, "manual-author")
    assert (await client.get(_PAUSE, headers=author)).status_code == 403
    assert (await client.put(_PAUSE, headers=author, json={"paused": True})).status_code == 403
    assert (await client.put(_PAUSE, json={"paused": True})).status_code == 403
    assert (
        await client.put(_PAUSE, headers=csrf(client), json={"paused": "false"})
    ).status_code == 422

    platform = await _register(client, _platform("Площадка редакции", "chosen"))
    other = await _register(client, _platform("Другая площадка", "excluded"))
    draft_id = await _new_draft(client, "Редакционный текст.")
    await _approve_texts(client, database_sessions, draft_id)
    preview = await _choose(client, draft_id, 0, [platform["name"]])
    english = next(item for item in preview["targets"] if item["language"] == "en")
    manual_url = f"/api/v1/distribution/{draft_id}/destinations/{english['destination_id']}/manual"
    excluded = other["destinations"][0]["id"]
    excluded_url = f"/api/v1/distribution/{draft_id}/destinations/{excluded}/manual"
    assert (await client.get(manual_url)).status_code == 409

    approval = await _confirm(client, draft_id, preview["preview_token"])
    assert (await client.get(manual_url, headers=author)).status_code == 403
    assert (await client.get(excluded_url)).status_code == 409
    package = await client.get(manual_url)
    assert package.status_code == 200
    assert package.headers["cache-control"] == "private, no-store"
    assert package.json() == {
        "language": "en",
        "title": "Headline en",
        "text": "Editorial text en",
        "platform": platform["name"],
        "destination_url": english["url"],
        "image": None,
        "source_url": None,
    }

    for _ in range(2):
        assert (await client.put(_PAUSE, headers=csrf(client), json={"paused": True})).json() == {
            "paused": True
        }
    app = create_app(migrated_schema)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url=str(client.base_url)) as restarted,
    ):
        await login(restarted, "owner", _OWNER_PASSWORD)
        assert (await restarted.get(_PAUSE)).json() == {"paused": True}
        assert (await restarted.get(manual_url)).status_code == 409
        assert (await restarted.get(f"{_APPROVALS}/{draft_id}")).json()["approval"] == approval

    with pytest.raises(AssertionError, match="Нельзя удалить настройку действующей паузы"):
        run_cli(migrated_schema, "alembic", "downgrade", "0020_external_candidate_decision")
    assert (await client.put(_PAUSE, headers=csrf(client), json={"paused": False})).json() == {
        "paused": False
    }
    assert (await client.get(manual_url)).json() == package.json()
    async with database_sessions() as session:
        actions = (
            await session.scalars(
                select(SecurityAudit.action).where(
                    SecurityAudit.action.in_(("publication.paused", "publication.resumed"))
                )
            )
        ).all()
        assert sorted(actions) == ["publication.paused", "publication.resumed"]

    run_cli(migrated_schema, "alembic", "downgrade", "0020_external_candidate_decision")
    run_cli(migrated_schema, "alembic", "upgrade", "head")
    assert (await client.get(_PAUSE)).json() == {"paused": False}
    assert (await client.get(manual_url)).json() == package.json()
    removed = await _choose(client, draft_id, preview["selection_version"], [])
    assert not removed["approval"]["current"]
    assert (await client.get(manual_url)).status_code == 409


async def test_manual_publication_requires_review_of_changed_tags(
    editorial_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, _platform("Площадка редакции", "manual"))
    draft_id = await _new_draft(client, "Редакционный текст.")
    await _approve_texts(client, database_sessions, draft_id)
    preview = await _choose(client, draft_id, 0, [platform["name"]])
    await _confirm(client, draft_id, preview["preview_token"])

    draft_path = f"{_CONTENT}/{draft_id}"
    draft = (await client.get(draft_path)).json()
    tags = ["#Validation", "#Experimentation"]
    changed = await client.put(
        draft_path + "/tags",
        headers=csrf(client),
        json={"version": draft["version"], "tags": tags},
    )
    assert changed.status_code == 200, changed.text

    approval_path = f"{_APPROVALS}/{draft_id}"
    stale = await client.post(
        approval_path,
        headers=csrf(client),
        json={"expected_preview_token": preview["preview_token"]},
    )
    assert stale.status_code == 409, stale.text
    current = (await client.get(approval_path)).json()
    assert current["tags"] == tags
    assert not current["approval"]["current"]

    english = next(item for item in current["targets"] if item["language"] == "en")
    manual_url = f"/api/v1/distribution/{draft_id}/destinations/{english['destination_id']}/manual"
    assert (await client.get(manual_url)).status_code == 409
    await _accept_localized(client, draft_path)
    current = (await client.get(approval_path)).json()
    await _confirm(client, draft_id, current["preview_token"])
    package = await client.get(manual_url)
    assert package.status_code == 200, package.text
    assert package.json()["text"] == f"Editorial text en\n\n{' '.join(tags)}"


async def test_scheduled_manual_release_preserves_attempts_and_confirmed_result(
    editorial_client: AsyncClient, database_sessions: Sessions, migrated_schema: Settings
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    author = await _author(client, "schedule-author")
    first = await _register(client, _platform("Редакционная площадка", "editorial"))
    other = await _register(client, _platform("Другая площадка", "other"))
    draft_id = await _new_draft(client, "Собственный пост для выпуска по расписанию.")
    await _approve_texts(client, database_sessions, draft_id)
    preview = await _choose(client, draft_id, 0, [first["name"]])
    approved = await _confirm(client, draft_id, preview["preview_token"])
    schedule_url = f"/api/v1/distribution/{draft_id}/schedule"
    manual_root = f"/api/v1/distribution/{draft_id}/destinations"
    urls = {
        target["language"]: f"{manual_root}/{target['destination_id']}/manual"
        for target in preview["targets"]
    }

    def plan(minutes: int) -> dict[str, str]:
        return {
            "approval_id": str(approved["id"]),
            "scheduled_at": (utc_now() + timedelta(minutes=minutes)).isoformat(),
        }

    assert (await client.get(schedule_url)).status_code == 404
    assert (await client.put(schedule_url, headers=author, json=plan(1))).status_code == 403
    wrong = {**plan(1), "approval_id": str(uuid4())}
    assert (await client.put(schedule_url, headers=csrf(client), json=wrong)).status_code == 409
    future = await client.put(schedule_url, headers=csrf(client), json=plan(60))
    assert future.status_code == 200, future.text
    expected = {target["destination_id"] for target in preview["targets"]}
    assert {row["destination_id"] for row in future.json()["destinations"]} == expected
    assert (await client.post(urls["en"], headers=csrf(client))).status_code == 409

    past = plan(-5)
    assert (await client.put(schedule_url, headers=csrf(client), json=past)).status_code == 200
    await client.put(_PAUSE, headers=csrf(client), json={"paused": True})
    assert (await client.post(urls["en"], headers=csrf(client))).status_code == 409
    await client.put(_PAUSE, headers=csrf(client), json={"paused": False})
    foreign = f"{manual_root}/{other['destinations'][0]['id']}/manual"
    assert (await client.post(foreign, headers=csrf(client))).status_code == 409
    assert (await client.delete(urls["sr-Latn"], headers=csrf(client))).status_code == 204
    assert (await client.delete(urls["sr-Latn"], headers=csrf(client))).status_code == 204
    assert (await client.post(urls["sr-Latn"], headers=csrf(client))).status_code == 409

    app = create_app(migrated_schema)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url=str(client.base_url)) as restarted,
    ):
        await login(restarted, "owner", _OWNER_PASSWORD)
        responses = await asyncio.gather(
            restarted.post(urls["en"], headers=csrf(restarted)),
            restarted.post(urls["en"], headers=csrf(restarted)),
        )
        assert [response.status_code for response in responses] == [200, 200]
        english = responses[0].json()
        assert english == responses[1].json()
        assert english["publication"]["text"] == "Editorial text en"
        assert (await restarted.delete(urls["en"], headers=csrf(restarted))).status_code == 409

    async with database_sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ManualDeliveryAttempt)
                .where(ManualDeliveryAttempt.state == "started")
            )
            == 1
        )

    # Previously approved account can be reconciled after the editor changes the selection.
    changed = await _choose(
        client, draft_id, preview["selection_version"], [first["name"], other["name"]]
    )
    revised = await _confirm(client, draft_id, changed["preview_token"])
    assert not (await client.get(schedule_url)).json()["approval_current"]
    assert (await client.post(urls["ru"], headers=csrf(client))).status_code == 409
    new_plan = {**past, "approval_id": revised["id"]}
    assert (await client.put(schedule_url, headers=csrf(client), json=new_plan)).status_code == 409

    result = {
        "attempt_id": english["attempt_id"],
        "outcome": "published",
        "publication_url": "https://editorial.test/en/posts/first",
    }
    assert (await client.put(urls["ru"], headers=csrf(client), json=result)).status_code == 409
    await client.put(_PAUSE, headers=csrf(client), json={"paused": True})
    recorded = await client.put(urls["en"], headers=csrf(client), json=result)
    assert recorded.status_code == 200 and recorded.json()["state"] == "published"
    assert (
        await client.put(urls["en"], headers=csrf(client), json=result)
    ).json() == recorded.json()
    with pytest.raises(AssertionError, match="Нельзя удалить сохранённое расписание"):
        run_cli(migrated_schema, "alembic", "downgrade", "0021_publication_pause")
    assert (await client.get(schedule_url)).json()["approval_id"] == approved["id"]
    different = {**result, "publication_url": "https://editorial.test/en/posts/other"}
    assert (await client.put(urls["en"], headers=csrf(client), json=different)).status_code == 409
    await client.put(_PAUSE, headers=csrf(client), json={"paused": False})

    assert (await client.put(schedule_url, headers=csrf(client), json=new_plan)).status_code == 200
    assert (await client.post(urls["en"], headers=csrf(client))).status_code == 409
    russian = await client.post(urls["ru"], headers=csrf(client))
    assert russian.status_code == 200, russian.text
    absent = {"attempt_id": russian.json()["attempt_id"], "outcome": "not_published"}
    absence_record = await client.put(urls["ru"], headers=csrf(client), json=absent)
    assert absence_record.status_code == 200 and absence_record.json()["state"] == "absent"
    assert (await client.post(urls["ru"], headers=csrf(client))).status_code == 409

    moved = _platform(first["name"], "editorial")
    moved["destinations"][0]["url"] = "https://editorial.test/english"
    moved["expected_version"] = first["version"]
    assert (
        await client.put(f"{_CHANNELS}/{first['id']}", headers=csrf(client), json=moved)
    ).status_code == 200
    relocated = (await client.get(f"{_APPROVALS}/{draft_id}")).json()
    renewed = await _confirm(client, draft_id, relocated["preview_token"])
    assert (
        await client.put(
            schedule_url, headers=csrf(client), json={**past, "approval_id": renewed["id"]}
        )
    ).status_code == 200
    new_attempt = await client.post(urls["en"], headers=csrf(client))
    assert new_attempt.status_code == 200, new_attempt.text
    assert new_attempt.json()["attempt_id"] != english["attempt_id"]
    assert new_attempt.json()["publication"]["destination_url"] == "https://editorial.test/english"
    assert (
        await client.put(urls["en"], headers=csrf(client), json=result)
    ).json() == recorded.json()


async def test_editor_chooses_exact_and_independent_destinations_for_two_posts(
    editorial_client: AsyncClient, database_sessions: Sessions, migrated_schema: Settings
) -> None:
    client = editorial_client
    assert (await client.get(_CHANNELS)).status_code == 401
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    assert (await client.get(_CHANNELS)).json() == []
    author = await _author(client, "channel-author")
    assert (await client.get(_CHANNELS, headers=author)).status_code == 403
    first_payload = _platform("Форум редакции", "forum")
    assert (await client.post(_CHANNELS, headers=author, json=first_payload)).status_code == 403
    bad = {**first_payload, "destinations": first_payload["destinations"][:2]}
    assert (await client.post(_CHANNELS, headers=csrf(client), json=bad)).status_code == 422
    first = await _register(client, first_payload)
    assert (
        await client.post(_CHANNELS, headers=csrf(client), json=first_payload)
    ).status_code == 409
    second = await _register(client, _platform("Другая площадка", "other"))
    assert {target["language"] for target in first["destinations"]} == _LANGUAGES

    draft_ids = [
        await _new_draft(client, text) for text in ("Первый материал.", "Второй материал.")
    ]
    first_approval = f"{_APPROVALS}/{draft_ids[0]}"
    assert (await client.get(first_approval, headers=author)).status_code == 403
    assert (
        await client.put(
            f"{first_approval}/destinations",
            headers=author,
            json={"expected_version": 0, "platform_names": [first["name"]]},
        )
    ).status_code == 403
    empty = (await client.get(first_approval)).json()
    assert empty["selection_version"] == 0 and empty["blocker"] == "choose_destinations"
    assert set(empty["available_platform_names"]) == {first["name"], second["name"]}
    assert empty["selected_platform_names"] == []
    token = {"expected_preview_token": empty["preview_token"]}
    assert (await client.post(first_approval, headers=author, json=token)).status_code == 403
    assert (await client.post(first_approval, headers=csrf(client), json=token)).status_code == 409
    rejected = await client.put(
        f"{_APPROVALS}/{draft_ids[0]}/destinations",
        headers=csrf(client),
        json={"expected_version": 0, "platform_names": ["Отсутствующая площадка"]},
    )
    assert rejected.status_code == 409

    decisions = {}
    for draft_id, platform in zip(draft_ids, (first, second), strict=True):
        waiting = await _choose(client, draft_id, 0, [platform["name"]])
        assert waiting["blocker"] == "review_pending"
        assert (
            await client.put(
                f"{_APPROVALS}/{draft_id}/destinations",
                headers=csrf(client),
                json={"expected_version": 0, "platform_names": []},
            )
        ).status_code == 409
        text_decision = await _approve_texts(client, database_sessions, draft_id)
        url = f"{_APPROVALS}/{draft_id}"
        preview = (await client.get(url)).json()
        assert preview["blocker"] is None and preview["selected_platform_names"] == [
            platform["name"]
        ]
        assert {target["destination_id"] for target in preview["targets"]} == {
            target["id"] for target in platform["destinations"]
        }
        for target in preview["targets"]:
            version = text_decision["languages"][target["language"]]
            assert target["revision_id"] == version["revision_id"]
            assert target["report_id"] == version["report"]["id"]
            assert target["mode"] == "manual"
            language = target["language"]
            assert preview["languages"][language]["text"] == version["text"]
            assert preview["languages"][language]["title"] == version["title"]
        async with database_sessions() as session:
            jobs = list(await session.scalars(select(Job.id).order_by(Job.id)))
        attempt, repeat = await asyncio.gather(
            _confirm(client, draft_id, preview["preview_token"]),
            _confirm(client, draft_id, preview["preview_token"]),
        )
        assert attempt == repeat and attempt["current"]
        assert attempt["review_id"] == text_decision["decision"]["id"]
        assert attempt["targets"] == preview["targets"]
        decisions[draft_id] = attempt
        async with database_sessions() as session:
            assert list(await session.scalars(select(Job.id).order_by(Job.id))) == jobs

    async with database_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PublicationApproval)) == 2

    reopened_app = create_app(migrated_schema)
    async with (
        reopened_app.router.lifespan_context(reopened_app),
        AsyncClient(
            transport=ASGITransport(app=reopened_app),
            base_url="https://editorial.test",
            cookies=client.cookies,
        ) as reopened,
    ):
        for draft_id, platform in zip(draft_ids, (first, second), strict=True):
            restored = await reopened.get(f"{_APPROVALS}/{draft_id}")
            assert restored.status_code == 200
            assert restored.json()["selected_platform_names"] == [platform["name"]]
            assert restored.json()["approval"] == decisions[draft_id]


async def test_route_selection_and_text_changes_require_new_approval(
    editorial_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform_input = _platform("Площадка с изменениями", "mutable")
    platform = await _register(client, platform_input)
    draft_id = await _new_draft(client, "Материал для согласования.")
    await _approve_texts(client, database_sessions, draft_id)
    preview = await _choose(client, draft_id, 0, [platform["name"]])
    original = await _confirm(client, draft_id, preview["preview_token"])
    updated = {**platform_input, "expected_version": 1}
    updated["destinations"][0] = {**updated["destinations"][0], "enabled": False}
    result = await client.put(f"{_CHANNELS}/{platform['id']}", headers=csrf(client), json=updated)
    assert result.status_code == 200 and result.json()["version"] == 2
    assert (
        await client.put(f"{_CHANNELS}/{platform['id']}", headers=csrf(client), json=updated)
    ).status_code == 409

    url = f"{_APPROVALS}/{draft_id}"
    refreshed = (await client.get(url)).json()
    assert refreshed["approval"]["id"] == original["id"] and not refreshed["approval"]["current"]
    assert len(refreshed["targets"]) == 2 and len(original["targets"]) == 3
    assert (
        await client.post(
            url, headers=csrf(client), json={"expected_preview_token": preview["preview_token"]}
        )
    ).status_code == 409
    second = await _confirm(client, draft_id, refreshed["preview_token"])
    assert second["id"] != original["id"]
    removed = await _choose(client, draft_id, 1, [])
    assert removed["blocker"] == "choose_destinations" and not removed["approval"]["current"]
    restored = await _choose(client, draft_id, 2, [platform["name"]])
    assert restored["selection_version"] == 3 and not restored["approval"]["current"]
    third = await _confirm(client, draft_id, restored["preview_token"])
    assert third["id"] != second["id"]

    platform_url = f"{_CHANNELS}/{platform['id']}"
    disabled = await client.put(
        platform_url,
        headers=csrf(client),
        json={**updated, "expected_version": 2, "enabled": False},
    )
    assert disabled.status_code == 200, disabled.text
    unavailable = (await client.get(url)).json()
    assert unavailable["blocker"] == "unavailable_platforms"
    assert unavailable["unavailable_platform_names"] == [platform["name"]]
    assert unavailable["available_platform_names"] == []
    assert not unavailable["approval"]["current"]
    reactivated = await client.put(
        platform_url, headers=csrf(client), json={**updated, "expected_version": 3}
    )
    assert reactivated.status_code == 200, reactivated.text
    preview_again = (await client.get(url)).json()
    assert preview_again["blocker"] is None and not preview_again["approval"]["current"]
    fourth = await _confirm(client, draft_id, preview_again["preview_token"])
    assert fourth["id"] != third["id"]

    draft_url = f"{_CONTENT}/{draft_id}"
    current_draft = (await client.get(draft_url)).json()
    changed = await client.patch(
        draft_url,
        headers=csrf(client),
        json={
            "version": current_draft["version"],
            "language": "en",
            "text": "Changed publication.",
        },
    )
    assert changed.status_code == 200, changed.text
    stale = (await client.get(url)).json()
    assert stale["blocker"] == "review_pending" and not stale["approval"]["current"]
    assert stale["approval"]["targets"] == fourth["targets"]


async def test_new_fact_check_invalidates_the_exact_publication_approval(
    editorial_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, _platform("Редакционная площадка", "forum"))
    draft_id = await _new_draft(client, "Материал для проверки.")
    await _approve_texts(client, database_sessions, draft_id)
    preview = await _choose(client, draft_id, 0, [platform["name"]])
    approved = await _confirm(client, draft_id, preview["preview_token"])

    await _record_passed(
        database_sessions, UUID(draft_id), UUID(preview["languages"]["en"]["revision_id"])
    )
    path = f"{_APPROVALS}/{draft_id}"
    updated = (await client.get(path)).json()
    assert updated["languages"]["en"]["report_id"] != preview["languages"]["en"]["report_id"]
    assert updated["blocker"] == "review_pending"
    assert updated["approval"]["targets"] == approved["targets"]
    assert not updated["approval"]["current"]
    assert (
        await client.post(
            path, headers=csrf(client), json={"expected_preview_token": preview["preview_token"]}
        )
    ).status_code == 409


async def test_publication_migration_preserves_review_and_refuses_to_discard_approval(
    editorial_client: AsyncClient, database_sessions: Sessions, migrated_schema: Settings
) -> None:
    revision = "0017_publication_targets"
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    migration = scripts.get_revision(revision)
    assert migration is not None and isinstance(migration.down_revision, str)
    previous = migration.down_revision
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    draft_id = await _new_draft(client, "Публикация существовала до миграции.")
    await _approve_texts(client, database_sessions, draft_id)
    review_path = f"{_CONTENT}/{draft_id}/review"
    review = (await client.get(review_path)).json()
    review_query = (
        select(
            EditorialReview.id,
            EditorialReview.draft_version,
            EditorialReview.decision,
            EditorialReview.revision_ids,
            EditorialReview.report_ids,
        )
        .where(EditorialReview.draft_id == UUID(draft_id))
        .order_by(EditorialReview.id)
    )
    async with database_sessions() as session:
        saved_reviews = (await session.execute(review_query)).all()
    assert len(saved_reviews) == 2
    run_cli(migrated_schema, "alembic", "downgrade", previous)

    run_cli(migrated_schema, "alembic", "upgrade", revision)
    async with database_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Platform)) == 0
        assert (await session.execute(review_query)).all() == saved_reviews
    run_cli(migrated_schema, "alembic", "downgrade", previous)
    async with database_sessions() as session:
        assert (await session.execute(review_query)).all() == saved_reviews

    run_cli(migrated_schema, "alembic", "upgrade", "head")
    assert (await client.get(review_path)).json() == review
    platform = await _register(client, _platform("Редакционная площадка", "forum"))
    preview = await _choose(client, draft_id, 0, [platform["name"]])
    approved = await _confirm(client, draft_id, preview["preview_token"])
    with pytest.raises(AssertionError, match="Downgrade would discard publication"):
        run_cli(migrated_schema, "alembic", "downgrade", previous)
    assert (await client.get(f"{_APPROVALS}/{draft_id}")).json()["approval"] == approved


async def test_changing_an_image_invalidates_the_exact_publication_approval(
    migrated_schema: Settings, database_sessions: Sessions
) -> None:
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        image_storage=ImageStorageFixture(),
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        platform = await _register(client, _platform("Площадка с изображениями", "images"))
        draft_id = await _new_draft(client, "Публикуем текст и изображение.")
        url = f"{_CONTENT}/{draft_id}"
        attached = await _upload(client, url, csrf(client), _png("blue"), 1)
        assert attached.status_code == 200, attached.text
        await _approve_texts(client, database_sessions, draft_id)
        preview = await _choose(client, draft_id, 0, [platform["name"]])
        assert preview["image"] == attached.json()["image"]
        approved = await _confirm(client, draft_id, preview["preview_token"])
        assert approved["image_id"] == preview["image"]["id"]
        target_id = approved["targets"][0]["destination_id"]
        manual_url = f"/api/v1/distribution/{draft_id}/destinations/{target_id}/manual"
        assert (await client.get(manual_url)).json()["image"] == preview["image"]

        replacement = await _upload(
            client, url, csrf(client), _png("red"), preview["draft_version"]
        )
        assert replacement.status_code == 200, replacement.text
        approval_path = f"{_APPROVALS}/{draft_id}"
        result = await client.post(
            approval_path,
            headers=csrf(client),
            json={
                "expected_preview_token": preview["preview_token"],
            },
        )
        assert result.status_code == 409
        refreshed = (await client.get(approval_path)).json()
        assert refreshed["image"] == replacement.json()["image"]
        assert refreshed["approval"]["image_id"] == approved["image_id"]
        assert refreshed["approval"]["current"] is False
        assert (await client.get(manual_url)).status_code == 409


async def _external_draft_for_publication(
    client: AsyncClient,
    database_sessions: Sessions,
    editor: Principal,
    *,
    telegram: bool,
) -> tuple[str, UUID, UUID, str]:
    access = SourceUpdate(access=SourceAccess.PUBLIC)
    channel = "https://t.me/testmarket"
    channel_id = "-1001234567890"
    async with database_sessions.begin() as session:
        source = await register_source(
            session,
            SourceDraft(
                adapter="telegram" if telegram else "rss",
                external_id=channel_id if telegram else "source-for-release",
                display_name="Контрольный источник",
                url=channel if telegram else "https://example.test/feed",
            ),
            principal=editor,
        )
        await update_source(session, source.id, access, editor)
        await set_source_enabled(session, source.id, True, editor, kind=SourceKind.EXTERNAL)
        result = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(
                    SourceImportEvent(
                        external_id=f"{channel_id}:8" if telegram else "publication",
                        revision="one",
                        url=f"{channel}/8"
                        if telegram
                        else "https://example.test/articles/reference",
                        published_at=utc_now(),
                        telegram_protected_content=False if telegram else None,
                    ),
                ),
            ),
        )
    prepared = await run_batch(database_sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    assert prepared.succeeded == 1
    created = await client.post(
        _CONTENT + "/from-source",
        headers=csrf(client),
        json={
            "language": "ru",
            "material_language": "en",
            "text": "Сравниваем методы измерения ликвидности.",
            "source_revision_id": str(result.records[0].revision_id),
        },
    )
    assert created.status_code == 201, created.text
    draft = created.json()
    return str(draft["id"]), source.id, result.records[0].revision_id, str(draft["source_url"])


@pytest.mark.parametrize("telegram", [False, True], ids=["rss", "telegram"])
async def test_source_revocation_invalidates_approval_until_editor_renews_it(
    editorial_client: AsyncClient, database_sessions: Sessions, telegram: bool
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(client, database_sessions)
    platform = await _register(client, _platform("Редакционная площадка", "editorial"))
    access = SourceUpdate(access=SourceAccess.PUBLIC)
    draft_id, source_id, _, source_url = await _external_draft_for_publication(
        client, database_sessions, editor, telegram=telegram
    )
    await _approve_texts(client, database_sessions, draft_id)
    preview = await _choose(client, draft_id, 0, [platform["name"]])
    approved = await _confirm(client, draft_id, preview["preview_token"])
    target_id = approved["targets"][0]["destination_id"]
    manual_url = f"/api/v1/distribution/{draft_id}/destinations/{target_id}/manual"
    assert (await client.get(manual_url)).json()["source_url"] == source_url

    async with database_sessions.begin() as session:
        await revoke_source_access(session, source_id, principal=editor)
    path = f"{_APPROVALS}/{draft_id}"
    blocked = (await client.get(path)).json()
    assert blocked["blocker"] == "source_unavailable"
    assert blocked["approval"]["id"] == approved["id"]
    assert blocked["approval"]["current"] is False
    assert (await client.get(manual_url)).status_code == 409
    denied = await client.post(
        path, headers=csrf(client), json={"expected_preview_token": blocked["preview_token"]}
    )
    assert denied.status_code == 409

    async with database_sessions.begin() as session:
        await update_source(session, source_id, access, editor)
        await set_source_enabled(session, source_id, True, editor, kind=SourceKind.EXTERNAL)
    restored = (await client.get(path)).json()
    assert restored["blocker"] is None
    assert restored["approval"]["current"] is False
    assert restored["preview_token"] != preview["preview_token"]
    assert (await client.get(manual_url)).status_code == 409
    renewed = await _confirm(client, draft_id, restored["preview_token"])
    assert renewed["id"] != approved["id"] and renewed["current"]
    assert (await client.get(manual_url)).status_code == 200


async def test_legacy_forward_draft_requires_approval_of_the_link_before_new_delivery(
    editorial_client: AsyncClient, database_sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(client, database_sessions)
    platform = await _register(client, _platform("Редакционная площадка", "editorial"))
    draft_id, _, revision_id, source_url = await _external_draft_for_publication(
        client, database_sessions, editor, telegram=True
    )
    async with database_sessions.begin() as session:
        draft = await session.get_one(Draft, UUID(draft_id))
        draft.attribution = "forward"
    await _approve_texts(client, database_sessions, draft_id)

    def old_publication_source(draft: Draft) -> PublicationSource | None:
        source = publication_source(draft)
        assert source is not None
        return source.model_copy(update={"attribution": "forward"})

    path = f"{_APPROVALS}/{draft_id}"
    distribution = f"/api/v1/distribution/{draft_id}"
    schedule_url = f"{distribution}/schedule"
    with monkeypatch.context() as old_runtime:
        old_runtime.setattr(approval, "publication_source", old_publication_source)
        original = await _choose(client, draft_id, 0, [platform["name"]])
        assert original["source"] == {"url": source_url, "attribution": "forward"}
        approved = await _confirm(client, draft_id, original["preview_token"])
        schedule = await client.put(
            schedule_url, headers=csrf(client), json={"approval_id": approved["id"]}
        )
        assert schedule.status_code == 200, schedule.text
        urls = {
            target["language"]: f"{distribution}/destinations/{target['destination_id']}/manual"
            for target in schedule.json()["destinations"]
        }
        started = await client.post(urls["en"], headers=csrf(client))
        assert started.status_code == 200, started.text
        assert started.json()["source_attribution"] == "forward"

    current = (await client.get(path)).json()
    assert current["source"] == {"url": source_url, "attribution": "link"}
    assert current["approval"]["id"] == approved["id"]
    assert current["approval"]["current"] is False
    assert current["preview_token"] != original["preview_token"]
    assert (await client.post(urls["ru"], headers=csrf(client))).status_code == 409
    stale = await client.post(
        path, headers=csrf(client), json={"expected_preview_token": original["preview_token"]}
    )
    assert stale.status_code == 409, stale.text

    async with database_sessions.begin() as session:
        revision = await session.get_one(SourceRevision, revision_id)
        revision.telegram_protected_content = True
    refresh = (await client.get(path)).json()
    assert refresh["blocker"] is None
    assert refresh["preview_token"] == current["preview_token"]
    confirmed = await _confirm(client, draft_id, refresh["preview_token"])
    assert confirmed["id"] != approved["id"]
    assert (await client.post(urls["ru"], headers=csrf(client))).status_code == 409

    public_url = "https://editorial.test/en/posts/original"
    result = {
        "attempt_id": started.json()["attempt_id"],
        "outcome": "published",
        "publication_url": public_url,
    }
    recorded = await client.put(urls["en"], headers=csrf(client), json=result)
    assert recorded.status_code == 200 and recorded.json()["publication_url"] == public_url
    schedule = await client.put(
        schedule_url, headers=csrf(client), json={"approval_id": confirmed["id"]}
    )
    assert schedule.status_code == 200, schedule.text
    assert (await client.post(urls["en"], headers=csrf(client))).status_code == 409
    renewed = await client.post(urls["ru"], headers=csrf(client))
    assert renewed.status_code == 200, renewed.text
    assert renewed.json()["source_attribution"] == "link"
    assert renewed.json()["publication"]["source_url"] == source_url
    assert (
        await client.put(urls["en"], headers=csrf(client), json=result)
    ).json() == recorded.json()

    async with database_sessions() as session:
        assert (await session.get_one(Draft, UUID(draft_id))).attribution == "forward"
        legacy = await session.get_one(PublicationApproval, UUID(approved["id"]))
        assert legacy.preview_token == original["preview_token"]
