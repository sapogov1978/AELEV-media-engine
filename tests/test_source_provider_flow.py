import base64
import hashlib
import hmac
import json
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from time import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from conftest import run_cli
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login
from test_security_integration import TICK_SECRET, tick_headers

from aelev_media_engine import source_sync
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalResponse
from aelev_media_engine.sources.models import SourceHistory
from aelev_media_engine.sources.schemas import SourceRevisionView
from aelev_media_engine.sources.service import read_source_revisions

GITHUB_KEY = "github-fixture-secret"
TELEGRAM_KEY = "telegram_fixture_secret"
SOURCE_API = "/api/v1/sources/external"
INTERNAL_API = "/api/v1/sources/internal"


@pytest.fixture
async def source_client(migrated_schema: Settings) -> AsyncIterator[AsyncClient]:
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


async def _confirm(
    client: AsyncClient, source_id: str, headers: dict[str, str], *, base: str = SOURCE_API
) -> None:
    response = await client.patch(
        f"{base}/{source_id}",
        headers=headers,
        json={"access": "public", "permissions": ["view"]},
    )
    assert response.status_code == 200, response.text

    assert not response.json()["enabled"]
    response = await client.put(
        f"{base}/{source_id}/enabled", headers=headers, json={"enabled": True}
    )
    assert response.status_code == 200 and response.json()["enabled"]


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
async def test_source_crud_is_scoped_in_api(source_client: AsyncClient) -> None:
    headers = await _editor(source_client)
    internal, external = INTERNAL_API, SOURCE_API
    for path in (internal, external):
        empty = await source_client.get(path)
        assert empty.status_code == 200 and empty.json() == []

    repository = {
        "adapter": "github",
        "external_id": "106",
        "display_name": "AELEV",
        "url": "https://github.com/AELEV/example/blob/main/CHANGELOG.md",
    }
    feed = {
        "adapter": "rss",
        "external_id": "external-feed",
        "display_name": "Внешний источник",
        "url": "https://news.example.test/feed.xml",
    }
    assert (await source_client.post(internal, headers=headers, json=feed)).status_code == 409
    invalid = await source_client.post(
        external, headers=headers, json={**feed, "kind": "development"}
    )
    assert invalid.status_code == 422

    ids = {}
    for path, draft in ((internal, repository), (external, feed)):
        created = await source_client.post(path, headers=headers, json=draft)
        assert created.status_code == 201, created.text
        source = created.json()
        assert source["kind"] == ("development" if path == internal else "external")
        assert source["status"] == "candidate" and not source["enabled"]
        ids[path] = source["id"]

    for path, other, draft in ((internal, external, repository), (external, internal, feed)):
        source_url = f"{path}/{ids[path]}"
        assert (await source_client.get(source_url)).json()["id"] == ids[path]
        assert [row["id"] for row in (await source_client.get(path)).json()] == [ids[path]]
        wrong = f"{path}/{ids[other]}"
        assert (await source_client.get(wrong)).status_code == 404
        assert (
            await source_client.patch(wrong, headers=headers, json={"access": "public"})
        ).status_code == 404
        assert (await source_client.delete(wrong, headers=headers)).status_code == 404
        toggle = source_url + "/enabled"
        enabled = {"enabled": True}
        disabled = {"enabled": False}
        assert (
            await source_client.put(wrong + "/enabled", headers=headers, json=enabled)
        ).status_code == 404
        assert (await source_client.put(toggle, headers=headers, json=enabled)).status_code == 409
        assert (
            await source_client.put(toggle, headers=headers, json={"enabled": "true"})
        ).status_code == 422
        assert (
            await source_client.patch(source_url, headers=headers, json=enabled)
        ).status_code == 422
        assert (
            await source_client.patch(source_url, headers=headers, json={"status": "paused"})
        ).status_code == 422

        updated = await source_client.patch(
            source_url, headers=headers, json={"access": "public", "display_name": "Обновлено"}
        )
        assert updated.status_code == 200 and not updated.json()["enabled"]
        assert updated.json()["display_name"] == "Обновлено"
        active = await source_client.put(toggle, headers=headers, json=enabled)
        assert active.status_code == 200 and active.json()["enabled"]
        again = await source_client.put(toggle, headers=headers, json=enabled)
        assert again.status_code == 200 and again.json() == active.json()
        stopped = await source_client.put(toggle, headers=headers, json=disabled)
        assert stopped.status_code == 200 and not stopped.json()["enabled"]
        assert stopped.json()["access"] == "public"
        still_stopped = await source_client.put(toggle, headers=headers, json=disabled)
        assert still_stopped.status_code == 200 and still_stopped.json() == stopped.json()
        resumed = await source_client.put(toggle, headers=headers, json=enabled)
        assert resumed.status_code == 200 and resumed.json()["enabled"]
        for _ in range(2):
            removed = await source_client.delete(source_url, headers=headers)
            assert removed.status_code == 204 and not removed.content
        assert (await source_client.get(source_url)).status_code == 404
        assert (await source_client.get(path)).json() == []
        archived = await source_client.patch(source_url, headers=headers, json={"access": "public"})
        assert archived.status_code == 404
        assert (await source_client.put(toggle, headers=headers, json=enabled)).status_code == 404

        restored = await source_client.post(path, headers=headers, json=draft)
        assert restored.status_code == 201 and restored.json()["id"] == ids[path]
        assert restored.json()["status"] == "candidate" and not restored.json()["enabled"]
        assert restored.json()["access"] == "unverified"
        assert restored.json()["cursor"] is None


@pytest.mark.postgres
async def test_telegram_webhook_imports_and_worker_prepares_selected_channel(
    migrated_schema: Settings,
    source_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    headers = await _editor(source_client)
    candidate = await source_client.post(
        SOURCE_API,
        headers=headers,
        json={
            "adapter": "telegram",
            "external_id": "-1001234567890",
            "display_name": "Канал",
            "url": "https://t.me/testchan",
        },
    )
    assert candidate.status_code == 201, candidate.text
    source_id = candidate.json()["id"]
    await _confirm(source_client, source_id, headers)
    post = {
        "message_id": 25,
        "date": 1_796_128_000,
        "text": "Выдержка недоступна для хранения",
        "chat": {"id": -1001234567890, "type": "channel", "username": "testchan"},
    }
    payload = {"update_id": 201, "channel_post": post}
    path = "/webhooks/telegram"
    webhook = {"X-Telegram-Bot-Api-Secret-Token": TELEGRAM_KEY}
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
    assert current.text is None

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

    withdrawn = await source_client.patch(
        f"{SOURCE_API}/{source_id}", headers=headers, json={"access": "revoked"}
    )
    assert withdrawn.status_code == 200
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


@pytest.mark.postgres
async def test_discover_and_poll_github_public_changelog_by_immutable_sha(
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
    ) -> ExternalResponse:
        assert operation.provider == "github" and operation.operation == "read"
        assert allowed_origins == ("https://api.github.com",)
        assert "application/json" in allowed_content_types
        assert headers["Accept"] == "application/vnd.github+json"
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
        value: object
        if address.path == "/users/AELEV/repos":
            value = [
                repository,
                {**repository, "id": 107, "private": True, "visibility": "private"},
            ]
        elif address.path == "/repos/AELEV/Example":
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
            value = repository
        elif address.path == "/repos/AELEV/Example/git/ref/heads/main":
            value = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": head}}
        else:
            assert address.path == "/repos/AELEV/Example/contents/CHANGELOG.md"
            assert address.query == f"ref={head}"
            encoded = changelog.encode()
            value = {
                "type": "file",
                "path": "CHANGELOG.md",
                "encoding": "base64",
                "size": len(encoded),
                "content": base64.b64encode(encoded).decode(),
            }
        body = json.dumps(value).encode()
        assert len(body) <= max_body_bytes
        return ExternalResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=body,
            url=endpoint,
            content_type="application/json",
        )

    monkeypatch.setattr(source_sync, "request_external", transport)
    headers = await _editor(source_client)
    candidates, next_page = await source_sync.discover_github_sources(database_sessions, "AELEV")
    (candidate,) = candidates
    assert candidate.status == "candidate" and candidate.external_id == "106" and next_page is None
    source_id = str(candidate.id)
    source_url = f"{INTERNAL_API}/{source_id}"
    assert (await source_client.get(source_url)).json()["status"] == "candidate"
    waiting = await source_client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
    assert waiting.json()["claimed"] == 0
    await _confirm(source_client, source_id, headers, base=INTERNAL_API)
    first = await source_client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
    assert first.status_code == 200 and first.json()["succeeded"] == 2
    stored = (await source_client.get(source_url)).json()
    assert stored["cursor"] == head and stored["initial_completed_at"]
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
    assert (await source_client.get(source_url)).json()["cursor"] == head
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
    assert calls[-1].endswith(f"/contents/CHANGELOG.md?ref={head}")
    active = await source_client.get(source_url)
    assert active.json()["cursor"] == head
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
    active = await source_client.get(source_url)
    assert active.json()["status"] == "paused" and active.json()["access"] == "revoked"
    assert active.json()["cursor"] == "c" * 40
    assert len(await _source_revisions(database_sessions, source_id)) == 3


@pytest.mark.postgres
async def test_feed_batch_is_discarded_if_editor_disables_source_during_fetch(
    source_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await _editor(source_client)
    feed_url = "https://feed.example.test/news.xml"
    candidate = await source_client.post(
        SOURCE_API,
        headers=headers,
        json={
            "adapter": "rss",
            "external_id": "editorial-feed",
            "display_name": "Лента",
            "url": feed_url,
        },
    )
    assert candidate.status_code == 201
    source_id = candidate.json()["id"]
    await _confirm(source_client, source_id, headers)

    async def transport(operation: CredentialScope, endpoint: str, **_: object) -> ExternalResponse:
        assert operation.provider == "rss" and endpoint == feed_url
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
    interrupted = await source_client.post(
        "/internal/tick", headers=tick_headers(uuid4(), int(time()))
    )
    assert interrupted.status_code == 200 and interrupted.json()["succeeded"] == 1
    value = (await source_client.get(f"{SOURCE_API}/{source_id}")).json()
    assert value["cursor"] is None and not value["enabled"]
    skipped = await source_client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
    assert skipped.json()["claimed"] == 0
