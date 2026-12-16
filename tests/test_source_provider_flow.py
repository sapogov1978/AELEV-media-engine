import hashlib
import hmac
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from conftest import accept_screened_candidate, editor_principal, github_repository_html, run_cli
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login
from test_security_integration import TICK_SECRET, tick_headers

from aelev_media_engine import source_sync
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault
from aelev_media_engine.security.egress import ExternalResponse
from aelev_media_engine.source_adapters.contracts import SourceRateLimited
from aelev_media_engine.source_adapters.runtime import RepositoryLocation, source_adapters
from aelev_media_engine.sources import api as source_api
from aelev_media_engine.sources.editorial import EditorialSource, editorial_sources_by_id
from aelev_media_engine.sources.models import SourceHistory
from aelev_media_engine.sources.schemas import (
    SourceAccess,
    SourceDraft,
    SourceKind,
    SourceOperation,
    SourceRevisionView,
    SourceStatus,
    SourceUpdate,
)
from aelev_media_engine.sources.service import (
    SOURCE_CREDENTIAL_OPERATION,
    get_source,
    read_source_revisions,
    register_source,
    revoke_source_access,
    update_source,
)

GITHUB_KEY = "github-fixture-secret"
TELEGRAM_KEY = "telegram_fixture_secret"
SOURCE_API = "/api/v1/sources/external"
INTERNAL_API = "/api/v1/sources/internal"


@pytest.fixture
async def source_client(
    migrated_schema: Settings, unavailable_telegram_preview: None
) -> AsyncIterator[AsyncClient]:
    configured = migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)})
    app = create_app(
        configured,
        inbound_settings=InboundSettings.model_validate(
            {
                "github_webhook_secret": GITHUB_KEY,
                "telegram_webhook_secret": TELEGRAM_KEY,
                "tick_secret": TICK_SECRET,
            }
        ),
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editor.test") as client,
    ):
        yield client


async def _editor(client: AsyncClient) -> dict[str, str]:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    return csrf(client)


async def _enable(client: AsyncClient, source_id: str, headers: dict[str, str]) -> None:
    response = await client.put(
        f"{SOURCE_API}/{source_id}/enabled", headers=headers, json={"enabled": True}
    )
    assert response.status_code == 200 and response.json()["enabled"], response.text


async def _source_revisions(
    sessions: async_sessionmaker[AsyncSession], source_id: str
) -> list[SourceRevisionView]:
    async with sessions.begin() as session:
        return await read_source_revisions(session, UUID(source_id), limit=100)


def _github_headers(payload: bytes, event: str = "push") -> dict[str, str]:
    signature = hmac.digest(GITHUB_KEY.encode(), payload, hashlib.sha256).hex()
    return {
        "X-GitHub-Delivery": str(uuid4()),
        "X-GitHub-Event": event,
        "X-Hub-Signature-256": f"sha256={signature}",
    }


@pytest.mark.postgres
async def test_source_crud_is_scoped_in_api(
    source_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers = await _editor(source_client)
    internal, external = INTERNAL_API, SOURCE_API
    for path in (internal, external):
        empty = await source_client.get(path)
        assert empty.status_code == 200 and empty.json() == []
    calls: list[str] = []

    async def transport(
        scope: CredentialScope, endpoint: str, **options: object
    ) -> ExternalResponse:
        if scope.provider == "web":
            calls.append(endpoint)
            feed = urlsplit(endpoint).path.endswith(".xml")
            media = "application/rss+xml" if feed else "text/html"
            content = b"<rss><channel/></rss>" if feed else b"<html><title>Source</title></html>"
            return ExternalResponse(200, media, {"content-type": media}, content, endpoint)
        assert scope.provider == "github"
        address = urlsplit(endpoint)
        owner, name, *file = address.path.lstrip("/").split("/")
        assert owner.casefold() == "aelev"
        calls.append(endpoint)
        sha = "a" * 40
        if file:
            assert options["allowed_origins"] == ("https://raw.githubusercontent.com",)
            assert file == [sha, "CHANGELOG.md"] and not address.query
            status = 404 if name == "absent" else 200
            return ExternalResponse(status, "text/plain", {}, b"# Changelog", endpoint)
        assert options["allowed_origins"] == ("https://github.com",)
        example = name.casefold() == "example"
        body = github_repository_html(
            106 if example else 107,
            "AELEV",
            "Example" if example else name,
            "stable",
            sha,
            public=name != "private",
        )
        return ExternalResponse(200, "text/html", {}, body, endpoint)

    monkeypatch.setattr(source_sync, "request_external", transport)
    repository = {"url": "github.com/aelev/example.git/?tab=readme-ov-file"}
    feed = {
        "adapter": "rss",
        "external_id": "external-feed",
        "display_name": "Внешний источник",
        "url": "https://news.example.test/feed.xml",
    }
    assert (await source_client.post(internal, headers=headers, json=feed)).status_code == 422
    for url in ("https://example.test/a/b", "https://github.com@127.0.0.1/aelev/example"):
        invalid = await source_client.post(internal, headers=headers, json={"url": url})
        assert invalid.status_code == 422
    assert not calls
    for name in ("private", "absent"):
        unavailable = await source_client.post(
            internal, headers=headers, json={"url": f"https://github.com/AELEV/{name}"}
        )
        assert unavailable.status_code == 404
    assert (await source_client.get(internal)).json() == []
    created = await source_client.post(internal, headers=headers, json=repository)
    assert created.status_code == 201, created.text
    internal_id = created.json()["id"]
    canonical = {
        "id": internal_id,
        "url": "https://github.com/AELEV/Example",
        "display_name": "AELEV/Example",
        "enabled": False,
    }
    assert created.json() == canonical
    assert (await source_client.get(internal)).json() == [canonical]
    for path, expected in ((internal, "1"), (external, "0")):
        past_end = await source_client.get(path, params={"include_total": True, "offset": 1})
        assert past_end.json() == []
        assert past_end.headers["X-Total-Count"] == expected
    repository_calls = len(calls)
    for url in (
        "https://github.com/aelev/EXAMPLE",
        "GITHUB.COM/AELEV/example.git/?tab=readme-ov-file",
        "https://github.com/AELEV/Example.GIT/",
    ):
        replay = await source_client.post(internal, headers=headers, json={"url": url})
        assert replay.status_code == 201 and replay.json() == canonical
    assert len(calls) == repository_calls
    async with database_sessions() as session:
        record = await get_source(session, UUID(internal_id))
        assert record.adapter == "github" and record.external_id == "106"
        assert record.access == "public"
        assert set(record.permissions) == {"view", "store", "model"}
        assert record.url == "https://github.com/AELEV/Example/blob/stable/CHANGELOG.md"

    invalid = await source_client.post(
        external, headers=headers, json={**feed, "kind": "development"}
    )
    assert invalid.status_code == 422
    assert (await source_client.post(external, headers=headers, json=feed)).status_code == 422
    feed = {"url": feed["url"]}
    created = await source_client.post(external, headers=headers, json=feed)
    assert created.status_code == 201 and created.json()["enabled"]
    assert set(created.json()) == {"id", "url", "enabled", "display_name"}
    page = await source_client.post(
        external, headers=headers, json={"url": "news.example.test/analysis"}
    )
    assert page.status_code == 201 and page.json()["enabled"]
    async with database_sessions() as session:
        assert (await get_source(session, UUID(page.json()["id"]))).adapter == "web"
        item = await get_source(session, UUID(created.json()["id"]))
        assert item.adapter == "rss" and item.access == "public"
        assert set(item.permissions) == {"view", "store", "model"}
    page_path = f"{external}/{page.json()['id']}"
    token = (await source_client.get(page_path + "/removal")).json()["confirmation"]
    removed_page = await source_client.delete(
        page_path, headers=headers, params={"confirmation": token}
    )
    assert removed_page.status_code == 204
    external_id = created.json()["id"]
    for root, key, other in (
        (internal, internal_id, external_id),
        (external, external_id, internal_id),
    ):
        path = f"{root}/{key}"
        wrong = f"{root}/{other}"
        assert (await source_client.get(path)).json()["id"] == key
        assert [row["id"] for row in (await source_client.get(root)).json()] == [key]
        assert (await source_client.get(wrong)).status_code == 404
        change = repository if root == internal else feed
        assert (await source_client.patch(wrong, headers=headers, json=change)).status_code == 404
        assert (
            await source_client.put(wrong + "/enabled", headers=headers, json={"enabled": True})
        ).status_code == 404
        assert (await source_client.delete(wrong, headers=headers)).status_code == 404
        for payload in ({"enabled": True}, {"status": "paused"}):
            assert (
                await source_client.patch(path, headers=headers, json=payload)
            ).status_code == 422

    source_url = f"{internal}/{internal_id}"
    repository_calls = len(calls)
    patched = await source_client.patch(source_url, headers=headers, json=repository)
    assert patched.status_code == 200 and patched.json() == canonical
    assert len(calls) > repository_calls
    different = await source_client.patch(
        source_url, headers=headers, json={"url": "https://github.com/AELEV/another"}
    )
    assert different.status_code == 409
    assert (await source_client.get(source_url)).json() == canonical

    external_url = f"{external}/{external_id}"
    access = await source_client.patch(external_url, headers=headers, json=feed)
    assert access.status_code == 200 and access.json()["enabled"]
    other = await source_client.patch(
        external_url, headers=headers, json={"url": "https://news.example.test/different.xml"}
    )
    assert other.status_code == 409
    for root, path, draft in ((internal, source_url, repository), (external, external_url, feed)):
        toggle = path + "/enabled"
        invalid = await source_client.put(toggle, headers=headers, json={"enabled": "true"})
        assert invalid.status_code == 422
        for state in (True, False, True):
            response = await source_client.put(toggle, headers=headers, json={"enabled": state})
            assert response.status_code == 200 and response.json()["enabled"] is state
            repeated = await source_client.put(toggle, headers=headers, json={"enabled": state})
            assert repeated.json() == response.json()
        listed = await source_client.get(path)
        if root == internal:
            assert listed.json() == {**canonical, "enabled": True}
            repository_calls = len(calls)
            replay = await source_client.post(root, headers=headers, json=repository)
            assert replay.status_code == 201 and replay.json() == listed.json()
            assert len(calls) == repository_calls
        token = (await source_client.get(path + "/removal")).json()["confirmation"]
        for _ in range(2):
            removed = await source_client.delete(
                path, headers=headers, params={"confirmation": token}
            )
            assert removed.status_code == 204 and not removed.content
        assert (await source_client.get(path)).status_code == 404
        assert (await source_client.get(root)).json() == []
        change = repository if root == internal else feed
        assert (await source_client.patch(path, headers=headers, json=change)).status_code == 404
        assert (
            await source_client.put(toggle, headers=headers, json={"enabled": True})
        ).status_code == 404
        repository_calls = len(calls)
        restored = await source_client.post(root, headers=headers, json=draft)
        assert restored.status_code == 201 and restored.json()["enabled"] is (root == external)
        assert restored.json()["id"] == path.rsplit("/", 1)[1]
        if root == internal:
            assert len(calls) > repository_calls


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("method", "retry_seconds", "expected"),
    [("POST", 17.1, "18"), ("PATCH", None, "60"), ("PATCH", -5, "1")],
)
async def test_repository_api_returns_retry_after(
    source_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    retry_seconds: float | None,
    expected: str,
) -> None:
    headers = await _editor(source_client)
    now = datetime.now(UTC)
    limited = False

    async def resolve(
        repository: RepositoryLocation, *, sessions: async_sessionmaker[AsyncSession]
    ) -> SourceDraft:
        assert (repository.owner, repository.name) == ("AELEV", "Example")
        if limited:
            retry_at = None if retry_seconds is None else now + timedelta(seconds=retry_seconds)
            raise SourceRateLimited(retry_at)
        return SourceDraft(
            adapter="github",
            external_id="106",
            display_name="AELEV/Example",
            url="https://github.com/AELEV/Example/blob/main/CHANGELOG.md",
            kind=SourceKind.DEVELOPMENT,
        )

    monkeypatch.setattr(source_api, "utc_now", lambda: now)
    monkeypatch.setattr(source_api, "resolve_repository", resolve)
    target = template = INTERNAL_API
    repository = {"url": "https://github.com/AELEV/Example"}
    if method == "PATCH":
        created = await source_client.post(target, headers=headers, json=repository)
        assert created.status_code == 201
        target += f"/{created.json()['id']}"
        template += "/{source_id}"

    limited = True
    response = await source_client.request(method, target, headers=headers, json=repository)
    assert response.status_code == 503, response.text
    assert response.headers["Retry-After"] == expected
    paths = (await source_client.get("/openapi.json")).json()["paths"]
    retry = paths[template][method.lower()]["responses"]["503"]["headers"]["Retry-After"]
    assert retry["schema"] == {"type": "integer", "minimum": 1}


@pytest.mark.postgres
@pytest.mark.usefixtures("daily_backup_done")
async def test_telegram_webhook_imports_and_worker_prepares_selected_channel(
    migrated_schema: Settings,
    source_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    headers = await _editor(source_client)
    candidate = await source_client.post(
        SOURCE_API,
        headers=headers,
        json={"url": "https://t.me/s/TestChan/25"},
    )
    assert candidate.status_code == 201, candidate.text
    source_id = candidate.json()["id"]
    assert candidate.json() == {
        "id": source_id,
        "url": "https://t.me/testchan",
        "enabled": False,
        "display_name": "@testchan",
    }
    waiting = await source_client.put(
        f"{SOURCE_API}/{source_id}/enabled", headers=headers, json={"enabled": True}
    )
    assert waiting.status_code == 409
    post = {
        "message_id": 25,
        "date": 1_796_128_000,
        "text": "Текст сообщения после подтверждения доступа",
        "chat": {"id": -1001234567890, "type": "channel", "username": "testchan"},
    }
    payload = {"update_id": 201, "channel_post": post}
    path = "/webhooks/telegram"
    webhook = {"X-Telegram-Bot-Api-Secret-Token": TELEGRAM_KEY}
    failed = await source_client.post(path, headers={}, json=payload)
    assert failed.status_code == 401
    proof = await source_client.post(path, headers=webhook, json={**payload, "update_id": 200})
    assert proof.status_code == 202
    assert (await source_client.get(f"{SOURCE_API}/{source_id}")).json()["enabled"] is False
    assert not await _source_revisions(database_sessions, source_id)
    await _enable(source_client, source_id, headers)
    repeated = await source_client.post(
        SOURCE_API, headers=headers, json={"url": "https://t.me/testchan"}
    )
    assert repeated.status_code == 201 and repeated.json()["id"] == source_id
    first = await source_client.post(path, headers=webhook, json=payload)
    replay = await source_client.post(path, headers=webhook, json=payload)
    assert (first.status_code, replay.status_code) == (202, 200)
    assert replay.json()["status"] == "duplicate"
    result = json.loads(run_cli(migrated_schema, "aelev_media_engine", "worker", "--once"))
    assert result["claimed"] == result["succeeded"] == 1

    revisions = await _source_revisions(database_sessions, source_id)
    assert len(revisions) == 1
    current = revisions[0]
    assert current.url == "https://t.me/testchan/25"
    assert current.published_at == datetime.fromtimestamp(1_796_128_000, UTC)
    assert current.prepared_at is not None
    assert current.text == post["text"]

    edited_post = {**post, "edit_date": 1_796_128_005}
    edit = await source_client.post(
        path, headers=webhook, json={"update_id": 203, "edited_channel_post": edited_post}
    )
    assert edit.status_code == 202
    out_of_order = await source_client.post(
        path, headers=webhook, json={"update_id": 202, "channel_post": post}
    )
    assert out_of_order.status_code == 202
    revisions = await _source_revisions(database_sessions, source_id)
    assert {item.revision for item in revisions} == {"1796128000:201", "1796128005:203"}
    assert all(item.published_at == current.published_at for item in revisions)

    async with database_sessions.begin() as session:
        await revoke_source_access(session, UUID(source_id))
    edited = {"update_id": 204, "edited_channel_post": {**post, "edit_date": 1_796_128_006}}
    ignored = await source_client.post(path, headers=webhook, json=edited)
    assert ignored.status_code == 202
    async with database_sessions() as session:
        action = await session.scalar(
            select(SourceHistory.action)
            .where(SourceHistory.source_id == UUID(source_id))
            .order_by(SourceHistory.version.desc())
            .limit(1)
        )
    assert action == "access_revoked"
    assert len(await _source_revisions(database_sessions, source_id)) == 2

    recheck = await source_client.patch(
        f"{SOURCE_API}/{source_id}", headers=headers, json={"url": "https://t.me/testchan"}
    )
    assert recheck.status_code == 200 and not recheck.json()["enabled"]
    proof = await source_client.post(path, headers=webhook, json={**edited, "update_id": 205})
    assert proof.status_code == 202
    await _enable(source_client, source_id, headers)
    assert len(await _source_revisions(database_sessions, source_id)) == 2


@pytest.mark.postgres
async def test_telegram_inbox_uses_observed_forwarding_protection_after_upgrade(
    source_client: AsyncClient,
    migrated_schema: Settings,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    headers = await _editor(source_client)
    source_url = "https://t.me/testchan"
    candidate = await source_client.post(SOURCE_API, headers=headers, json={"url": source_url})
    assert candidate.status_code == 201, candidate.text
    source_id = UUID(candidate.json()["id"])
    webhook = {"X-Telegram-Bot-Api-Secret-Token": TELEGRAM_KEY}
    date = int(time()) - 60
    chat = {"id": -1001234567890, "type": "channel", "username": "testchan"}
    post = {"message_id": 25, "date": date, "text": "Текст сообщения", "chat": chat}

    async def receive(
        update_id: int, message: dict[str, object], *, kind: str = "channel_post"
    ) -> None:
        response = await source_client.post(
            "/webhooks/telegram", headers=webhook, json={"update_id": update_id, kind: message}
        )
        assert response.status_code == 202, response.text

    async def tick(expected_jobs: int) -> None:
        response = await source_client.post(
            "/internal/tick", headers=tick_headers(uuid4(), int(time()))
        )
        assert response.status_code == 200, response.text
        assert response.json()["succeeded"] == expected_jobs

    await receive(400, post)
    await _enable(source_client, str(source_id), headers)
    await receive(401, post)
    await tick(1)
    content_url = "/api/v1/content"

    async def observed() -> dict[str, EditorialSource]:
        revisions = await _source_revisions(database_sessions, str(source_id))
        async with database_sessions.begin() as session:
            records = await editorial_sources_by_id(
                session, {r.id for r in revisions}, now=datetime.now(UTC)
            )
            return {record.url: record for record in records.values()}

    [initial] = (await observed()).values()
    assert initial.can_forward

    run_cli(migrated_schema, "alembic", "downgrade", "0011_int05_tick_batches")
    run_cli(migrated_schema, "alembic", "upgrade", "head")
    run_cli(migrated_schema, "alembic", "check")
    [legacy_post] = (await observed()).values()
    assert legacy_post.id == initial.id and not legacy_post.can_forward

    principal = await editor_principal(source_client, database_sessions)
    async with database_sessions.begin() as session:
        permissions = frozenset({SourceOperation.STORE, SourceOperation.MODEL})
        await update_source(session, source_id, SourceUpdate(permissions=permissions), principal)
        policy = (await get_source(session, source_id)).policy_version

    await receive(402, {**post, "message_id": 26, "has_protected_content": True})
    await receive(403, {**post, "message_id": 27})
    protected_chat = {**chat, "has_protected_content": True}
    await receive(404, {**post, "message_id": 28, "chat": protected_chat})
    await tick(3)
    assert (await source_client.get(f"{content_url}/inbox")).json() == []
    inbox = await observed()
    assert {url: item.can_forward for url, item in inbox.items()} == {
        f"{source_url}/25": False,
        f"{source_url}/26": False,
        f"{source_url}/27": True,
        f"{source_url}/28": False,
    }

    protected = inbox[f"{source_url}/26"]
    request = {
        "source_revision_id": str(protected.id),
        "language": "ru",
        "title": "Проверка метода",
        "text": "Комментарий редактора",
        "attribution": "forward",
    }
    draft_url = f"{content_url}/from-source"
    denied = await source_client.post(draft_url, headers=headers, json=request)
    assert denied.status_code == 422
    assert "Допустимое значение поля attribution — link" in denied.json()["detail"]
    await accept_screened_candidate(source_client, database_sessions, protected.id, policy)
    accepted = await source_client.post(
        draft_url, headers=headers, json={**request, "attribution": "link"}
    )
    assert accepted.status_code == 201 and accepted.json()["source_url"] == protected.url
    unprotected = inbox[f"{source_url}/27"]
    forward = await source_client.post(
        draft_url, headers=headers, json={**request, "source_revision_id": str(unprotected.id)}
    )
    assert forward.status_code == 422, forward.text

    draft_id = accepted.json()["id"]
    async with database_sessions.begin() as session:
        legacy = await session.get_one(Draft, UUID(draft_id))
        legacy.attribution = "forward"
    response = await source_client.get(f"{content_url}/external")
    assert response.status_code == 200, response.text
    [item] = response.json()["items"]
    assert item["draft_id"] == draft_id
    assert item["state"] != "source_unavailable"
    assert item["title"] == request["title"] and item["url"] == protected.url
    detail = await source_client.get(f"{content_url}/{draft_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["attribution"] == "forward"

    await receive(405, {**post, "edit_date": date + 1}, kind="edited_channel_post")
    # Новая ревизия и две карточки оригиналов без вызовов модели.
    await tick(3)
    restored = (await observed())[f"{source_url}/25"]
    assert restored.can_forward
    assert restored.id != initial.id
    assert restored.published_at == initial.published_at


@pytest.mark.postgres
async def test_telegram_webhook_revokes_lost_public_access_and_requires_scoped_private_access(
    source_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    headers = await _editor(source_client)
    candidate = await source_client.post(
        SOURCE_API, headers=headers, json={"url": "https://t.me/testchan"}
    )
    assert candidate.status_code == 201, candidate.text
    source_id = UUID(candidate.json()["id"])
    principal = await editor_principal(source_client, database_sessions)
    channel_id = -1_000_000_000_123
    permissions = frozenset({SourceOperation.VIEW, SourceOperation.STORE})
    webhook = {"X-Telegram-Bot-Api-Secret-Token": TELEGRAM_KEY}

    async def channel_post(
        update_id: int, *, username: str | None = None, chat_id: int = channel_id
    ) -> int:
        chat: dict[str, int | str] = {"id": chat_id, "type": "channel"}
        if username is not None:
            chat["username"] = username
        post = {
            "message_id": update_id,
            "date": 1_796_128_000,
            "text": "Содержимое канала",
            "chat": chat,
        }
        result = await source_client.post(
            "/webhooks/telegram",
            headers=webhook,
            json={"update_id": update_id, "channel_post": post},
        )
        return result.status_code

    assert await channel_post(300, username="testchan") == 202
    async with database_sessions.begin() as session:
        await update_source(session, source_id, SourceUpdate(permissions=permissions), principal)
    await _enable(source_client, str(source_id), headers)
    assert await channel_post(301, username="newchan") == 202
    (public,) = await _source_revisions(database_sessions, str(source_id))
    assert public.url == "https://t.me/newchan/301"
    assert public.text == "Содержимое канала"

    assert await channel_post(302) == 202
    assert await channel_post(303, username="finalchan") == 202
    async with database_sessions() as session:
        source = await get_source(session, source_id)
        assert source.status == SourceStatus.PAUSED
        assert source.access == SourceAccess.REVOKED
        assert await session.scalar(select(func.count()).select_from(Job)) == 1
    (stored,) = await _source_revisions(database_sessions, str(source_id))
    assert stored.id == public.id and stored.text is None

    source_path = f"{SOURCE_API}/{source_id}"
    used_url = "https://t.me/claimedchan"
    occupied = await source_client.post(SOURCE_API, headers=headers, json={"url": used_url})
    assert occupied.status_code == 201, occupied.text
    conflicting = await source_client.patch(source_path, headers=headers, json={"url": used_url})
    assert conflicting.status_code == 409
    assert conflicting.json()["detail"] == "Этот адрес уже подключён"

    new_url = "https://t.me/finalchan"
    recheck = await source_client.patch(source_path, headers=headers, json={"url": new_url})
    assert recheck.status_code == 200, recheck.text
    assert recheck.json() == {
        "id": str(source_id),
        "url": new_url,
        "enabled": False,
        "display_name": "@testchan",
    }

    assert await channel_post(303, username="finalchan") == 200
    assert await channel_post(304, username="finalchan", chat_id=-1001234567899) == 202
    unconfirmed = await source_client.put(
        f"{source_path}/enabled", headers=headers, json={"enabled": True}
    )
    assert unconfirmed.status_code == 409
    async with database_sessions() as session:
        source = await get_source(session, source_id)
        assert source.external_id == str(channel_id)
        assert source.status == SourceStatus.CANDIDATE
        assert source.access == SourceAccess.UNVERIFIED

    assert await channel_post(305, username="finalchan") == 202
    assert not (await source_client.get(source_path)).json()["enabled"]
    assert len(await _source_revisions(database_sessions, str(source_id))) == 1
    await _enable(source_client, str(source_id), headers)
    assert await channel_post(306, username="finalchan") == 202
    restored, _ = await _source_revisions(database_sessions, str(source_id))
    assert restored.url == f"{new_url}/306"
    assert restored.text == "Содержимое канала"

    scope = CredentialScope("telegram", str(channel_id), SOURCE_CREDENTIAL_OPERATION)
    vault = CredentialVault({"fixture": b"x" * 32}, "fixture")
    async with database_sessions.begin() as session:
        credential_id = await vault.store(session, scope, SecretStr("fixture-token"))
        await update_source(
            session,
            source_id,
            SourceUpdate(access=SourceAccess.AUTHORIZED, credential_id=credential_id),
            principal,
        )
    assert await channel_post(307) == 202
    private, _, _ = await _source_revisions(database_sessions, str(source_id))
    assert private.external_id == f"{channel_id}:307"
    assert private.url == "https://t.me/c/123/307"
    assert private.text == "Содержимое канала"

    async with database_sessions.begin() as session:
        await vault.revoke(session, credential_id, scope)
    assert await channel_post(308) == 503
    async with database_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Job)) == 3
    after_revoke = await _source_revisions(database_sessions, str(source_id))
    assert {item.id for item in after_revoke} == {public.id, restored.id, private.id}
    assert all(item.text is None for item in after_revoke)


@pytest.mark.postgres
@pytest.mark.usefixtures("daily_backup_done")
async def test_confirm_existing_repository_and_poll_public_changelog_by_immutable_sha(
    source_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    calls: list[str] = []
    head = "a" * 40
    limited = False
    revoke_during_read = False
    changelog = "# Changelog\n\n## 2026-10-01 · Первая версия\n\nОписание\n"
    repository = {
        "id": 106,
        "private": False,
        "visibility": "public",
        "name": "Example",
        "full_name": "AELEV/Example",
        "owner": {"login": "AELEV"},
        "default_branch": "main",
        "html_url": "https://github.com/AELEV/Example",
    }

    async def transport(
        operation: CredentialScope,
        endpoint: str,
        *,
        allowed_origins: tuple[str, ...],
        allowed_content_types: tuple[str, ...],
        headers: Mapping[str, str],
        max_body_bytes: int,
        before_request: Callable[[], Awaitable[None]] | None = None,
        **_: object,
    ) -> ExternalResponse:
        assert operation.provider == "github" and operation.operation == "read"
        assert before_request is None
        calls.append(endpoint)
        address = urlsplit(endpoint)
        if limited:
            return ExternalResponse(
                status_code=429,
                headers={"retry-after": "60"},
                body=b"",
                url=endpoint,
                content_type=None,
            )
        if address.hostname == "github.com":
            assert allowed_origins == ("https://github.com",)
            assert headers["Accept"] == "text/html"
            assert address.path in {"/AELEV/Example", "/AELEV/Example/tree/refs/heads/main"}
            if revoke_during_read:
                payload = json.dumps(
                    {"action": "privatized", "repository": {"id": 106, "private": True}}
                ).encode()
                received = await source_client.post(
                    "/webhooks/github",
                    content=payload,
                    headers=_github_headers(payload, "repository"),
                )
                assert received.status_code == 202
            body = github_repository_html(
                106,
                "AELEV",
                "Example",
                "main",
                head,
                explicit_branch="/tree/" in address.path,
            )
            media = "text/html"
        else:
            assert allowed_origins == ("https://raw.githubusercontent.com",)
            assert headers["Accept"] == "text/plain"
            assert address.path == f"/AELEV/Example/{head}/CHANGELOG.md" and not address.query
            body = changelog.encode()
            media = "text/plain"
        assert len(body) <= max_body_bytes
        assert allowed_content_types == (media,)
        return ExternalResponse(
            status_code=200,
            headers={"content-type": media},
            body=body,
            url=endpoint,
            content_type=media,
        )

    monkeypatch.setattr(source_sync, "request_external", transport)
    headers = await _editor(source_client)
    async with database_sessions.begin() as session:
        existing = await register_source(
            session,
            SourceDraft(
                adapter="github",
                external_id="106",
                display_name="AELEV/Example",
                url="https://github.com/AELEV/Example/blob/main/CHANGELOG.md",
                kind=SourceKind.DEVELOPMENT,
            ),
        )
        assert existing.status == "candidate"
        source_id = str(existing.id)
    source_url = f"{INTERNAL_API}/{source_id}"
    assert (await source_client.get(source_url)).json()["enabled"] is False
    waiting = await source_client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
    assert waiting.json()["claimed"] == 0
    registered = await source_client.post(
        INTERNAL_API, headers=headers, json={"url": "https://github.com/AELEV/Example"}
    )
    assert registered.status_code == 201 and registered.json()["id"] == source_id
    enabled = await source_client.put(
        source_url + "/enabled", headers=headers, json={"enabled": True}
    )
    assert enabled.status_code == 200 and enabled.json()["enabled"]
    first = await source_client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
    assert first.status_code == 200 and first.json()["succeeded"] == 2
    async with database_sessions() as session:
        source = await get_source(session, UUID(source_id))
        assert source.cursor == head and source.initial_completed_at
    (first_revision,) = await _source_revisions(database_sessions, source_id)

    head = "b" * 40
    changelog += "\n## 2026-11-01 · Дополнение\n\nЕщё запись\n"
    payload = json.dumps(
        {"repository": repository, "ref": "refs/heads/main", "forced": True}
    ).encode()
    pushed = await source_client.post(
        "/webhooks/github", content=payload, headers=_github_headers(payload)
    )
    assert pushed.status_code == 202
    second = await source_client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
    assert second.json()["succeeded"] == 2
    async with database_sessions() as session:
        assert (await get_source(session, UUID(source_id))).cursor == head
    revisions = await _source_revisions(database_sessions, source_id)
    assert len(revisions) == 2 and first_revision.id in {revision.id for revision in revisions}

    head = "c" * 40
    changelog += "\n## 2026-12-01 · Из webhook\n\nНовая запись\n"

    event = {"repository": repository, "ref": "refs/heads/main"}
    ignored_payload = json.dumps(
        {**event, "commits": [{"added": [], "modified": ["README.md"], "removed": []}]}
    ).encode()
    changed_payload = json.dumps(
        {
            **event,
            "after": "d" * 40,
            "commits": [{"added": [], "modified": ["CHANGELOG.md"], "removed": []}],
        }
    ).encode()
    webhook = "/webhooks/github"
    call_count = len(calls)
    ignored = await source_client.post(
        webhook, content=ignored_payload, headers=_github_headers(ignored_payload)
    )
    assert ignored.status_code == 202
    before = await source_client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
    assert before.json()["claimed"] == 0 and len(calls) == call_count
    delivery = _github_headers(changed_payload)
    queued = await source_client.post(webhook, content=changed_payload, headers=delivery)
    replay = await source_client.post(webhook, content=changed_payload, headers=delivery)
    assert (queued.status_code, replay.json()["status"]) == (202, "duplicate")
    same_event = await source_client.post(
        webhook, content=changed_payload, headers=_github_headers(changed_payload)
    )
    assert same_event.status_code == 202
    assert len(calls) == call_count

    limited = True
    limited_at = datetime.now(UTC)
    postponed = await source_client.post(
        "/internal/tick", headers=tick_headers(uuid4(), int(time()))
    )
    assert postponed.json()["claimed"] == postponed.json()["failed"] == 1
    limited = False
    waiting = await source_client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
    assert waiting.json()["claimed"] == 0
    async with database_sessions.begin() as session:
        job = await session.scalar(
            select(Job).where(
                Job.kind == source_sync.SOURCE_REFRESH_KIND, Job.state == JobState.QUEUED
            )
        )
        assert job is not None
        assert job.available_at >= limited_at + timedelta(seconds=60)
        job.available_at = datetime.now(UTC)

    recovered = await source_client.post(
        "/internal/tick", headers=tick_headers(uuid4(), int(time()))
    )
    assert recovered.json()["claimed"] == recovered.json()["succeeded"] == 2
    assert calls[-1] == f"https://raw.githubusercontent.com/AELEV/Example/{head}/CHANGELOG.md"
    async with database_sessions() as session:
        assert (await get_source(session, UUID(source_id))).cursor == head
    revisions = await _source_revisions(database_sessions, source_id)
    assert len(revisions) == 3
    assert any(f"/blob/{head}/" in revision.url for revision in revisions)

    head = "e" * 40
    changelog += "\n## 2026-12-02 · Доступ отозван во время чтения\n\nТекст\n"
    changed_payload = json.dumps({**event, "after": head, "forced": True}).encode()
    received = await source_client.post(
        webhook, content=changed_payload, headers=_github_headers(changed_payload)
    )
    assert received.status_code == 202
    revoke_during_read = True
    ignored = await source_client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
    assert ignored.json()["claimed"] == ignored.json()["succeeded"] == 1
    assert (await source_client.get(source_url)).json()["enabled"] is False
    async with database_sessions() as session:
        source = await get_source(session, UUID(source_id))
        assert source.access == "revoked" and source.cursor == "c" * 40
    assert len(await _source_revisions(database_sessions, source_id)) == 3


@pytest.mark.postgres
async def test_feed_batch_is_discarded_if_editor_disables_source_during_fetch(
    source_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    headers = await _editor(source_client)
    feed_url = "https://feed.example.test/news.xml"

    async def transport(operation: CredentialScope, endpoint: str, **_: object) -> ExternalResponse:
        assert endpoint == feed_url
        if operation.provider != "web":
            assert operation.provider == "rss"
            stopped = await source_client.put(
                f"{SOURCE_API}/{source_id}/enabled", headers=headers, json={"enabled": False}
            )
            assert stopped.status_code == 200 and not stopped.json()["enabled"]
        return ExternalResponse(
            status_code=200,
            headers={"content-type": "application/rss+xml"},
            body=b'<rss version="2.0"><channel><item><guid>news-01</guid><title>News</title>'
            b"<link>https://feed.example.test/entry</link></item></channel></rss>",
            url=feed_url,
            content_type="application/rss+xml",
        )

    monkeypatch.setattr(source_sync, "request_external", transport)
    candidate = await source_client.post(SOURCE_API, headers=headers, json={"url": feed_url})
    assert candidate.status_code == 201, candidate.text
    source_id = candidate.json()["id"]
    await _enable(source_client, source_id, headers)
    interrupted = await source_client.post(
        "/internal/tick", headers=tick_headers(uuid4(), int(time()))
    )
    assert interrupted.status_code == 200 and interrupted.json()["succeeded"] == 1
    value = (await source_client.get(f"{SOURCE_API}/{source_id}")).json()
    assert not value["enabled"]
    async with database_sessions() as session:
        assert (await get_source(session, UUID(source_id))).cursor is None
    skipped = await source_client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
    assert skipped.json()["claimed"] == 0


@pytest.mark.postgres
async def test_legacy_rss_media_type_is_registered_and_polled(
    source_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    headers = await _editor(source_client)
    feed_url = "https://feed.example.test/news.rss"
    media_type = "application/x-rss+xml"
    calls: list[str] = []

    async def transport(
        operation: CredentialScope, endpoint: str, **options: object
    ) -> ExternalResponse:
        assert endpoint == feed_url
        allowed_types = options["allowed_content_types"]
        assert isinstance(allowed_types, tuple) and media_type in allowed_types
        calls.append(operation.provider)
        return ExternalResponse(
            status_code=200,
            headers={"content-type": media_type},
            body=b'<rss version="2.0"><channel><item><guid>news-01</guid><title>News</title>'
            b"<link>https://feed.example.test/entry</link>"
            b"<description>Article text</description></item></channel></rss>",
            url=feed_url,
            content_type=media_type,
        )

    monkeypatch.setattr(source_sync, "request_external", transport)
    candidate = await source_client.post(SOURCE_API, headers=headers, json={"url": feed_url})
    assert candidate.status_code == 201, candidate.text
    source_id = candidate.json()["id"]
    assert candidate.json()["enabled"] is True

    result = await source_client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
    assert result.status_code == 200 and result.json()["succeeded"] == 2, result.text
    assert calls == ["web", "rss"]
    revisions = await _source_revisions(database_sessions, source_id)
    assert len(revisions) == 1
    assert revisions[0].external_id == "news-01"
    assert revisions[0].prepared_at is not None
    assert revisions[0].text == "Article text"


@pytest.mark.postgres
async def test_mounted_source_adapter_registers_and_polls_in_running_app(
    source_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    headers = await _editor(source_client)
    module = tmp_path / "mounted_source_fixture"
    module.mkdir()
    (module / "__init__.py").write_text("")
    (module / "sources.py").write_text(
        """
from aelev_media_engine.source_adapters.contracts import SourceBatch, SourceRecord
from aelev_media_engine.source_adapters.runtime import SourceAdapter
from aelev_media_engine.sources.schemas import SourceDraft

URL = "https://mounted-source.example.test/feed"

def find(address):
    if address == URL:
        return SourceDraft(adapter="mounted-feed", external_id="feed", display_name="Feed", url=URL)

async def probe(draft, transport):
    return True

async def read(source, sessions, transport):
    record = SourceRecord("first", "one", f"{source.url}/first", published_at=transport.clock())
    return SourceBatch((record,), "first", advance_cursor=True, initial_complete=True)

SOURCE_ADAPTER = SourceAdapter("mounted-feed", read, find_address=find, probe_address=probe)
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("AELEV_MEDIA_ADAPTERS_DIR", str(tmp_path))
    assert "mounted-feed" not in source_adapters()
    monkeypatch.setenv("AELEV_MEDIA_SOURCE_ADAPTERS_DIR", str(tmp_path))

    candidate = await source_client.post(
        SOURCE_API, headers=headers, json={"url": "https://mounted-source.example.test/feed"}
    )
    assert candidate.status_code == 201, candidate.text
    source_id = candidate.json()["id"]
    await _enable(source_client, source_id, headers)
    result = await source_client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
    assert result.status_code == 200 and result.json()["succeeded"] == 2, result.text
    [revision] = await _source_revisions(database_sessions, source_id)
    assert revision.external_id == "first" and revision.prepared_at is not None
    async with database_sessions() as session:
        source = await get_source(session, UUID(source_id))
        assert source.adapter == "mounted-feed" and source.cursor == "first"
