import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from hashlib import sha256
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from conftest import accept_screened_candidate, editor_principal, run_cli
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_editorial_api import _editorial_token
from test_editorial_api import editorial_client as editorial_client
from test_editorial_images import ImageStorageFixture, _jpeg, _png, _upload
from test_editorial_translation import _accept_original, _record_passed
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.development_cover import change_cover
from aelev_media_engine.editorial.images import attach_image, get_draft_image
from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.editorial.review_models import EditorialReview
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import api as publication_api
from aelev_media_engine.publication import approval
from aelev_media_engine.publication.automatic_content import publication_source
from aelev_media_engine.publication.automatic_schedule import dispatch_publication_now
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.control_transport import ControlObservation
from aelev_media_engine.publication.models import (
    Platform,
    PublicationApproval,
)
from aelev_media_engine.publication.schemas import PublicationSource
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
PUBLICATION_FIXTURE_KEY = "publication-fixture"


class PublicationFixturePublisher:
    def __init__(self) -> None:
        self.sent: list[AutomaticDeliveryRequest] = []

    def permits_target(self, request: AutomaticDeliveryRequest) -> bool:
        return request.credential_ref == f"fixture:{request.destination_id}"

    def supports_content(self, request: AutomaticDeliveryRequest) -> bool:
        return bool(request.title or request.text)

    async def publish(self, request: AutomaticDeliveryRequest) -> ControlObservation:
        self.sent.append(request)
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="accepted",
            provider_reference=f"fixture:{request.attempt_id}",
        )

    async def lookup(
        self, request: AutomaticDeliveryRequest, provider_reference: str | None
    ) -> ControlObservation:
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="published" if provider_reference else "unknown",
            provider_reference=provider_reference,
        )


@pytest.fixture
async def publication_client(migrated_schema: Settings) -> AsyncIterator[AsyncClient]:
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        automatic_adapters={PUBLICATION_FIXTURE_KEY: PublicationFixturePublisher()},
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        yield client


async def _qualify_fixture_routes(sessions: Sessions, platform: dict[str, Any]) -> dict[str, UUID]:
    routes = {}
    async with sessions.begin() as session:
        for destination in platform["destinations"]:
            if not destination["enabled"] or destination["url"] is None:
                continue
            target = destination["id"]
            route = await propose_control_route(
                session,
                UUID(target),
                adapter_key=PUBLICATION_FIXTURE_KEY,
                credential_ref=f"fixture:{target}",
                now=utc_now(),
            )
            await session.flush()
            saved = await session.get_one(ControlRoute, route.id)
            saved.qualified_at = utc_now()
            routes[target] = route.id
    return routes


async def _legacy_manual_approval(
    client: AsyncClient, sessions: Sessions, preview: dict[str, Any]
) -> PublicationApproval:
    draft_id = UUID(preview["draft_id"])
    editor = await editor_principal(client, sessions)
    review = (await client.get(f"{_CONTENT}/{draft_id}/review")).json()
    targets = []
    for target in preview["targets"]:
        values = {
            key: value for key, value in target.items() if key not in {"route_id", "route_version"}
        }
        targets.append({**values, "mode": "manual"})
    previous = PublicationApproval(
        id=uuid4(),
        draft_id=draft_id,
        draft_version=preview["draft_version"],
        selection_version=preview["selection_version"],
        editor_id=editor.actor_id,
        review_id=UUID(review["decision"]["id"]),
        preview_token=sha256(b"legacy-manual-approval").hexdigest(),
        targets=targets,
        created_at=utc_now() - timedelta(seconds=1),
    )
    async with sessions.begin() as session:
        session.add(previous)
    return previous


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


async def _release_photo(client: AsyncClient, sessions: Sessions, draft_id: str) -> None:
    """Фото для тестовых издателей, которые проверяют метаданные вложения."""
    async with sessions.begin() as session:
        draft = await session.get_one(Draft, UUID(draft_id))
        if await get_draft_image(session, draft.id):
            return
        editor = await editor_principal(client, sessions)
        storage = ImageStorageFixture()
        if draft.kind is MaterialKind.DEVELOPMENT:
            await change_cover(session, editor, storage, 0, _jpeg(), "image/jpeg")
        else:
            await attach_image(
                session,
                storage,
                draft,
                version=draft.version,
                actor_id=editor.actor_id,
                content=_jpeg(),
                media_type="image/jpeg",
            )


async def _approve_texts(
    client: AsyncClient, sessions: Sessions, draft_id: str, *, photo: bool = True
) -> dict[str, Any]:
    if photo:
        await _release_photo(client, sessions, draft_id)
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


async def test_publish_now_dispatches_only_the_selected_post(
    publication_client: AsyncClient,
    database_sessions: Sessions,
    migrated_schema: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    sent: list[str] = []
    publish = PublicationFixturePublisher.publish

    async def collect(
        adapter: PublicationFixturePublisher, request: AutomaticDeliveryRequest
    ) -> ControlObservation:
        sent.append(request.text)
        return await publish(adapter, request)

    monkeypatch.setattr(PublicationFixturePublisher, "publish", collect)
    held: set[UUID] = set()

    async def dispatch_during_read(sessions: Sessions, approval_id: UUID, **kwargs: Any) -> None:
        if approval_id in held:
            await dispatch_publication_now(sessions, approval_id, **kwargs)
            return
        held.add(approval_id)
        async with database_sessions.begin() as session:
            draft_id = await session.scalar(
                select(Draft.id)
                .join(PublicationApproval, PublicationApproval.draft_id == Draft.id)
                .where(PublicationApproval.id == approval_id)
                .with_for_update(read=True, of=Draft)
            )
            assert draft_id is not None
            task = asyncio.create_task(dispatch_publication_now(sessions, approval_id, **kwargs))
            await asyncio.wait({task}, timeout=0.15)
            assert not task.done()
        await task

    monkeypatch.setattr(publication_api, "dispatch_publication_now", dispatch_during_read)
    platform = await _register(client, _platform("Редакция", "editor-actions"))
    await _qualify_fixture_routes(database_sessions, platform)
    for text, immediate in (("Обычный выпуск.", False), ("Немедленный выпуск.", True)):
        created = await client.post(
            _CONTENT,
            headers=csrf(client),
            json={"language": "ru", "title": "Заголовок", "text": text, "author_approved": True},
        )
        assert created.status_code == 201, created.text
        draft_id = created.json()["id"]
        result = await client.put(
            f"{_CONTENT}/{draft_id}/release-languages",
            headers=csrf(client),
            json={"version": 1, "languages": ["ru"]},
        )
        assert result.status_code == 200, result.text
        await _release_photo(client, database_sessions, draft_id)
        own_drafts = await client.get(
            _CONTENT, params={"source_group": "own", "release_approved": False}
        )
        assert [item["id"] for item in own_drafts.json()] == [draft_id]
        path = f"{_APPROVALS}/{draft_id}"
        preview = (await client.get(path)).json()
        assert not preview["texts_ready"]
        review_url = f"{_CONTENT}/{draft_id}/review"
        review = (await client.get(review_url)).json()
        accepted = await client.post(
            review_url,
            headers=csrf(client),
            json={
                "expected_version": review["version"],
                "expected_review_token": review["review_token"],
                "decision": "accepted",
            },
        )
        assert accepted.status_code == 200, accepted.text
        preview = (await client.get(path)).json()
        assert preview["texts_ready"] and preview["approval"] is None
        if immediate:
            unavailable = await client.post(
                path,
                headers=csrf(client),
                json={
                    "expected_preview_token": preview["preview_token"],
                    "publish_now": True,
                },
            )
            assert unavailable.status_code == 409, unavailable.text
        preview = await _choose(client, draft_id, 0, [platform["name"]])
        approved = await client.post(
            path,
            headers=csrf(client),
            json={
                "expected_preview_token": preview["preview_token"],
                "publish_now": immediate,
            },
        )
        assert approved.status_code == 200, approved.text
        await _release_photo(client, database_sessions, draft_id)
        own_drafts = await client.get(
            _CONTENT, params={"source_group": "own", "release_approved": False}
        )
        assert own_drafts.json() == []
        assert sent == ([text] if immediate else [])
        if not immediate:
            run_cli(migrated_schema, "alembic", "downgrade", "0051_author_approved_own_posts")
            run_cli(migrated_schema, "alembic", "upgrade", "head")
            retained = (await client.get(path)).json()["approval"]
            assert retained["current"] and retained["id"] == approved.json()["id"]
        if immediate:
            repeated = await client.post(
                path,
                headers=csrf(client),
                json={
                    "expected_preview_token": preview["preview_token"],
                    "publish_now": True,
                },
            )
            assert repeated.status_code == 200, repeated.text
            assert repeated.json()["id"] == approved.json()["id"]
            assert sent == [text]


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


@pytest.mark.parametrize("with_article", [False, True], ids=["original", "article"])
async def test_replacing_publication_link_blocks_release_until_approved_again(
    publication_client: AsyncClient, database_sessions: Sessions, with_article: bool
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, _platform("Редакционная площадка", "editorial"))
    await _qualify_fixture_routes(database_sessions, platform)
    original_url = "https://t.me/testmarket/42"
    article_url = "https://publisher.test/article" if with_article else None
    substituted_url = (
        "https://publisher.test/substituted" if with_article else "https://t.me/testmarket/43"
    )
    created = await client.post(
        f"{_CONTENT}/external",
        headers=csrf(client),
        json={
            "language": "ru",
            "material_language": "en",
            "text": "Почему имеет смысл сохранять результаты проверки гипотез.",
            "url": original_url,
            "article_url": article_url,
        },
    )
    assert created.status_code == 201, created.text
    draft_id = created.json()["id"]
    tags = ["#SignalDetection", "#Validation", "#AI", "#ML", "#Research"]
    selected = await client.put(
        f"{_CONTENT}/{draft_id}/tags",
        headers=csrf(client),
        json={"version": created.json()["version"], "tags": tags},
    )
    assert selected.status_code == 200, selected.text
    await _approve_texts(client, database_sessions, draft_id)
    preview = await _choose(client, draft_id, 0, [platform["name"]])
    assert preview["source"] == {"url": article_url or original_url, "attribution": "link"}
    assert preview["tags"] == tags
    approved = await _confirm(client, draft_id, preview["preview_token"])
    path = f"{_APPROVALS}/{draft_id}"
    async with database_sessions.begin() as session:
        stored = await session.get_one(Draft, UUID(draft_id))
        if with_article:
            stored.article_url = substituted_url
        else:
            stored.source_url = substituted_url

    changed = (await client.get(path)).json()
    assert changed["draft_version"] == preview["draft_version"]
    assert changed["source"] == {"url": substituted_url, "attribution": "link"}
    assert changed["approval"]["current"] is False
    rejected = await client.post(
        path, headers=csrf(client), json={"expected_preview_token": preview["preview_token"]}
    )
    assert rejected.status_code == 409
    assert "источник" in rejected.json()["detail"]

    renewed = await _confirm(client, draft_id, changed["preview_token"])
    assert renewed["id"] != approved["id"]
    assert changed["source"]["url"] == substituted_url


async def test_approval_is_independent_of_routes_and_release_uses_only_ready_destinations(
    publication_client: AsyncClient, database_sessions: Sessions, migrated_schema: Settings
) -> None:
    client = publication_client
    assert (await client.get(_PAUSE)).status_code == 401
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    author = await _editorial_token(client, "publication-author")
    assert (await client.get(_PAUSE, headers=author)).status_code == 403
    assert (await client.put(_PAUSE, headers=author, json={"paused": True})).status_code == 403
    assert (await client.put(_PAUSE, json={"paused": True})).status_code == 403
    assert (
        await client.put(_PAUSE, headers=csrf(client), json={"paused": "false"})
    ).status_code == 422

    draft_id = await _new_draft(client, "Редакционный текст.")
    await _approve_texts(client, database_sessions, draft_id)
    path = f"{_APPROVALS}/{draft_id}"
    schedule = f"/api/v1/distribution/{draft_id}/schedule"
    empty = (await client.get(path)).json()
    scheduled_at = utc_now() + timedelta(hours=1)
    consent = await client.post(
        path,
        headers=csrf(client),
        json={
            "expected_preview_token": empty["preview_token"],
            "scheduled_at": scheduled_at.isoformat(),
        },
    )
    assert consent.status_code == 200, consent.text
    approved_without_platforms = consent.json()
    assert approved_without_platforms["current"] and approved_without_platforms["targets"] == []
    waiting = (await client.get(schedule)).json()
    assert waiting["approval_id"] == approved_without_platforms["id"]
    assert waiting["automatic_targets"] == []
    assert waiting["scheduled_at"] == scheduled_at.isoformat().replace("+00:00", "Z")
    with pytest.raises(AssertionError, match="Нельзя убрать согласования без назначений"):
        run_cli(migrated_schema, "alembic", "downgrade", "0034_material_languages")

    platform = await _register(client, _platform("Площадка редакции", "chosen"))
    other = await _register(client, _platform("Новая площадка", "new"))
    preview = await _choose(client, draft_id, 0, [platform["name"], other["name"]])
    assert preview["blocker"] == "automatic_route_unavailable"
    assert all(target["mode"] == "automatic" for target in preview["targets"])
    approved_without_routes = preview["approval"]
    assert approved_without_routes["current"]
    assert approved_without_routes["review_id"] == approved_without_platforms["review_id"]
    assert all("route_id" not in target for target in approved_without_routes["targets"])
    waiting = (await client.get(schedule)).json()
    assert waiting["approval_id"] == approved_without_routes["id"]
    target_id = preview["targets"][0]["destination_id"]
    manual = f"/api/v1/distribution/{draft_id}/destinations/{target_id}/manual"
    for method, suffix in (
        ("GET", ""),
        ("POST", ""),
        ("POST", "/retry"),
        ("PUT", ""),
        ("DELETE", ""),
    ):
        assert (
            await client.request(method, manual + suffix, headers=csrf(client))
        ).status_code == 404
    schema = (await client.get("/openapi.json")).json()
    assert all("/manual" not in path for path in schema["paths"] if "/distribution/" in path)

    await _qualify_fixture_routes(database_sessions, platform)
    ready = (await client.get(path)).json()
    assert ready["blocker"] is None
    assert ready["approval"]["current"]
    assert ready["approval"] == approved_without_routes
    ready_targets = [target for target in ready["targets"] if "route_id" in target]
    assert {target["destination_id"] for target in ready_targets} == {
        target["id"] for target in platform["destinations"]
    }
    assert (await client.get(schedule)).json() == waiting


async def test_editor_chooses_exact_and_independent_destinations_for_two_posts(
    publication_client: AsyncClient, database_sessions: Sessions, migrated_schema: Settings
) -> None:
    client = publication_client
    assert (await client.get(_CHANNELS)).status_code == 401
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    assert (await client.get(_CHANNELS)).json() == []
    author = await _editorial_token(client, "channel-author")
    assert (await client.get(_CHANNELS, headers=author)).status_code == 403
    first_payload = _platform("Форум редакции", "forum")
    assert (await client.post(_CHANNELS, headers=author, json=first_payload)).status_code == 403
    bad = {**first_payload, "destinations": first_payload["destinations"][:2]}
    assert (await client.post(_CHANNELS, headers=csrf(client), json=bad)).status_code == 422
    first = await _register(client, first_payload)
    await _qualify_fixture_routes(database_sessions, first)
    assert (
        await client.post(_CHANNELS, headers=csrf(client), json=first_payload)
    ).status_code == 409
    second = await _register(client, _platform("Другая площадка", "other"))
    await _qualify_fixture_routes(database_sessions, second)
    assert {target["language"] for target in first["destinations"]} == _LANGUAGES

    draft_ids = [
        await _new_draft(client, text) for text in ("Первый материал.", "Второй материал.")
    ]
    for identifier in draft_ids:
        await _release_photo(client, database_sessions, identifier)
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
            assert target["mode"] == "automatic"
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

    reopened_app = create_app(
        migrated_schema, automatic_adapters={PUBLICATION_FIXTURE_KEY: PublicationFixturePublisher()}
    )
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
    publication_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform_input = _platform("Площадка с изменениями", "mutable")
    platform = await _register(client, platform_input)
    await _qualify_fixture_routes(database_sessions, platform)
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
    await _qualify_fixture_routes(database_sessions, result.json())
    refreshed = (await client.get(url)).json()
    second = await _confirm(client, draft_id, refreshed["preview_token"])
    assert second["id"] != original["id"]
    removed = await _choose(client, draft_id, 1, [])
    assert removed["blocker"] == "choose_destinations" and removed["approval"]["current"]
    assert removed["approval"]["targets"] == []
    restored = await _choose(client, draft_id, 2, [platform["name"]])
    assert restored["selection_version"] == 3 and restored["approval"]["current"]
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
    await _qualify_fixture_routes(database_sessions, reactivated.json())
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
    publication_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, _platform("Редакционная площадка", "forum"))
    await _qualify_fixture_routes(database_sessions, platform)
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
    publication_client: AsyncClient, database_sessions: Sessions, migrated_schema: Settings
) -> None:
    revision = "0017_publication_targets"
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    migration = scripts.get_revision(revision)
    assert migration is not None and isinstance(migration.down_revision, str)
    previous = migration.down_revision
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    draft_id = await _new_draft(client, "Публикация существовала до миграции.")
    await _approve_texts(client, database_sessions, draft_id, photo=False)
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
    await _release_photo(client, database_sessions, draft_id)
    await _accept_localized(client, f"{_CONTENT}/{draft_id}")
    platform = await _register(client, _platform("Редакционная площадка", "forum"))
    await _qualify_fixture_routes(database_sessions, platform)
    preview = await _choose(client, draft_id, 0, [platform["name"]])
    approved = await _confirm(client, draft_id, preview["preview_token"])
    with pytest.raises(
        AssertionError, match="Нельзя убрать согласованный выбор автоматического маршрута"
    ):
        run_cli(migrated_schema, "alembic", "downgrade", previous)
    assert (await client.get(f"{_APPROVALS}/{draft_id}")).json()["approval"] == approved


async def test_changing_an_image_invalidates_the_exact_publication_approval(
    migrated_schema: Settings, database_sessions: Sessions
) -> None:
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        image_storage=ImageStorageFixture(),
        automatic_adapters={PUBLICATION_FIXTURE_KEY: PublicationFixturePublisher()},
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        platform = await _register(client, _platform("Площадка с изображениями", "images"))
        await _qualify_fixture_routes(database_sessions, platform)
        draft_id = await _new_draft(client, "Публикуем текст и изображение.")
        url = f"{_CONTENT}/{draft_id}"
        attached = await _upload(client, url, csrf(client), _png("blue"), 1)
        assert attached.status_code == 200, attached.text
        await _approve_texts(client, database_sessions, draft_id)
        preview = await _choose(client, draft_id, 0, [platform["name"]])
        assert preview["image"] == attached.json()["image"]
        approved = await _confirm(client, draft_id, preview["preview_token"])
        assert approved["image_id"] == preview["image"]["id"]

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


async def _external_draft_for_publication(
    client: AsyncClient,
    database_sessions: Sessions,
    editor: Principal,
    *,
    telegram: bool,
) -> tuple[str, UUID, UUID, str]:
    access = SourceUpdate(
        access=SourceAccess.PUBLIC,
        permissions=frozenset({SourceOperation.STORE, SourceOperation.MODEL}),
    )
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
                        text="Материал для исследования.",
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
    await accept_screened_candidate(
        client, database_sessions, result.records[0].revision_id, source.policy_version
    )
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
    publication_client: AsyncClient, database_sessions: Sessions, telegram: bool
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(client, database_sessions)
    platform = await _register(client, _platform("Редакционная площадка", "editorial"))
    await _qualify_fixture_routes(database_sessions, platform)
    access = SourceUpdate(access=SourceAccess.PUBLIC)
    draft_id, source_id, _, source_url = await _external_draft_for_publication(
        client, database_sessions, editor, telegram=telegram
    )
    await _approve_texts(client, database_sessions, draft_id)
    preview = await _choose(client, draft_id, 0, [platform["name"]])
    approved = await _confirm(client, draft_id, preview["preview_token"])
    assert preview["source"]["url"] == source_url

    async with database_sessions.begin() as session:
        await revoke_source_access(session, source_id, principal=editor)
    path = f"{_APPROVALS}/{draft_id}"
    blocked = (await client.get(path)).json()
    assert blocked["blocker"] == "source_unavailable"
    assert blocked["approval"]["id"] == approved["id"]
    assert blocked["approval"]["current"] is False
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
    renewed = await _confirm(client, draft_id, restored["preview_token"])
    assert renewed["id"] != approved["id"] and renewed["current"]


async def test_legacy_forward_draft_requires_approval_of_the_link_before_new_delivery(
    publication_client: AsyncClient, database_sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(client, database_sessions)
    platform = await _register(client, _platform("Редакционная площадка", "editorial"))
    await _qualify_fixture_routes(database_sessions, platform)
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
    current = (await client.get(path)).json()
    assert current["source"] == {"url": source_url, "attribution": "link"}
    assert current["approval"]["id"] == approved["id"]
    assert current["approval"]["current"] is False
    assert current["preview_token"] != original["preview_token"]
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

    schedule = await client.put(
        schedule_url, headers=csrf(client), json={"approval_id": confirmed["id"]}
    )
    assert schedule.status_code == 200, schedule.text
    assert schedule.json()["automatic_targets"] == confirmed["targets"]
    assert refresh["source"] == {"url": source_url, "attribution": "link"}

    async with database_sessions() as session:
        assert (await session.get_one(Draft, UUID(draft_id))).attribution == "forward"
        legacy = await session.get_one(PublicationApproval, UUID(approved["id"]))
        assert legacy.preview_token == original["preview_token"]
