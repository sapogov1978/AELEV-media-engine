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
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login
from test_security_integration import TICK_SECRET, tick_headers

from aelev_media_engine import source_sync
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalResponse

GITHUB_KEY = "github-fixture-secret"
TELEGRAM_KEY = "telegram_fixture_secret"
SOURCE_API = "/api/v1/sources"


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


async def _confirm(client: AsyncClient, source_id: str, headers: dict[str, str]) -> None:
    response = await client.post(
        f"{SOURCE_API}/{source_id}/confirm",
        headers=headers,
        json={"access": "public", "permissions": ["view"]},
    )
    assert response.status_code == 200, response.text


def _github_headers(payload: bytes, event: str = "push") -> dict[str, str]:
    signature = hmac.digest(GITHUB_KEY.encode(), payload, hashlib.sha256).hex()
    return {
        "X-GitHub-Delivery": str(uuid4()),
        "X-GitHub-Event": event,
        "X-Hub-Signature-256": f"sha256={signature}",
    }


@pytest.mark.postgres
async def test_source_workflows_are_scoped_in_api(
    source_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await _editor(source_client)
    internal = f"{SOURCE_API}/internal"
    external = f"{SOURCE_API}/external"
    for path in (internal, external):
        empty = await source_client.get(path)
        assert empty.status_code == 200 and empty.json() == []
    calls: list[str] = []

    async def github(scope: CredentialScope, endpoint: str, **_: object) -> ExternalResponse:
        assert scope.provider == "github"
        assert urlsplit(endpoint).path == "/users/AELEV/repos"
        calls.append(endpoint)
        return ExternalResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=json.dumps(
                [
                    {
                        "id": 106,
                        "private": False,
                        "visibility": "public",
                        "name": "Example",
                        "owner": {"login": "AELEV"},
                        "default_branch": "main",
                    }
                ]
            ).encode(),
            url=endpoint,
            content_type="application/json",
        )

    monkeypatch.setattr(source_sync, "request_external", github)
    found = await source_client.post(
        f"{internal}/github/discover", headers=headers, json={"account": "AELEV"}
    )
    assert found.status_code == 200, found.text
    (candidate,) = found.json()["candidates"]
    internal_id = candidate["id"]
    assert candidate["kind"] == "development" and candidate["status"] == "candidate"

    rss = {
        "adapter": "rss",
        "external_id": "external-feed",
        "display_name": "Внешний источник",
        "url": "https://news.example.test/feed.xml",
    }
    assert (await source_client.post(internal, headers=headers, json=rss)).status_code == 409
    invalid = await source_client.post(
        external, headers=headers, json={**rss, "kind": "development"}
    )
    assert invalid.status_code == 422
    created = await source_client.post(external, headers=headers, json=rss)
    assert created.status_code == 201
    external_id = created.json()["id"]
    confirmed = await source_client.post(
        f"{external}/{external_id}/confirm",
        headers=headers,
        json={"access": "public", "permissions": ["view"]},
    )
    assert confirmed.status_code == 200
    manual = await source_client.post(
        f"{external}/manual-import",
        headers=headers,
        json={"source_name": "Материал редактора", "url": "https://example.test/posts/1"},
    )
    assert manual.status_code == 202
    manual_id = manual.json()["source_id"]

    assert {row["id"] for row in (await source_client.get(internal)).json()} == {internal_id}
    assert {row["id"] for row in (await source_client.get(external)).json()} == {
        external_id,
        manual_id,
    }
    assert (await source_client.get(f"{internal}/timeline")).status_code == 200

    for path, wrong_id in ((internal, external_id), (external, internal_id)):
        wrong_source = f"{path}/{wrong_id}"
        assert (await source_client.get(wrong_source)).status_code == 404
        assert (await source_client.get(wrong_source + "/revisions")).status_code == 404
        assert (
            await source_client.patch(
                wrong_source, headers=headers, json={"display_name": "Другой"}
            )
        ).status_code == 404
        assert (
            await source_client.post(wrong_source + "/revoke", headers=headers)
        ).status_code == 404
        assert (
            await source_client.post(wrong_source + "/sync", headers=headers)
        ).status_code == 404
    assert len(calls) == 1
    combined = await source_client.get(SOURCE_API)
    assert {row["id"] for row in combined.json()} == {internal_id, external_id, manual_id}


@pytest.mark.postgres
async def test_telegram_webhook_imports_and_worker_prepares_selected_channel(
    migrated_schema: Settings, source_client: AsyncClient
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
            "kind": "external",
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

    revisions_path = f"{SOURCE_API}/{source_id}/revisions"
    revisions = (await source_client.get(revisions_path)).json()
    assert len(revisions) == 1
    current = revisions[0]
    assert current["url"] == "https://t.me/testchan/25"
    assert datetime.fromisoformat(current["published_at"]) == datetime.fromtimestamp(
        1_796_128_000, UTC
    )
    assert current["prepared_at"] is not None
    assert current["text"] is None

    edited_post = {**post, "edit_date": 1_796_128_005}
    edit = await source_client.post(
        path, headers=webhook, json={"update_id": 203, "edited_channel_post": edited_post}
    )
    assert edit.status_code == 202
    out_of_order = await source_client.post(
        path, headers=webhook, json={"update_id": 202, "channel_post": post}
    )
    assert out_of_order.status_code == 202
    revisions = (await source_client.get(revisions_path)).json()
    assert {item["revision"] for item in revisions} == {"1796128000:201", "1796128005:203"}
    assert all(item["published_at"] == current["published_at"] for item in revisions)

    withdrawn = await source_client.post(f"{SOURCE_API}/{source_id}/revoke", headers=headers)
    assert withdrawn.status_code == 200
    edited = {"update_id": 204, "edited_channel_post": {**post, "edit_date": 1_796_128_006}}
    ignored = await source_client.post(path, headers=webhook, json=edited)
    assert ignored.status_code == 202
    history = await source_client.get(f"{SOURCE_API}/{source_id}/history")
    assert history.status_code == 200
    assert history.json()[0]["action"] == "access_revoked"


@pytest.mark.postgres
async def test_discover_and_sync_github_public_changelog_by_immutable_sha(
    source_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, migrated_schema: Settings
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
    anonymous = await source_client.post(f"{SOURCE_API}/github/discover", json={"account": "AELEV"})
    assert anonymous.status_code == 401 and not calls
    headers = await _editor(source_client)
    discovery = await source_client.post(
        f"{SOURCE_API}/github/discover", headers=headers, json={"account": "AELEV"}
    )
    assert discovery.status_code == 200, discovery.text
    candidates = discovery.json()["candidates"]
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate["status"] == "candidate" and candidate["external_id"] == "106"
    source_id = candidate["id"]
    sync = f"{SOURCE_API}/{source_id}/sync"
    assert (await source_client.post(sync, headers=headers)).status_code == 403
    await _confirm(source_client, source_id, headers)
    first = await source_client.post(sync, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["cursor"] == head
    assert first.json()["initial_completed_at"]
    assert first.json()["records"][0]["created"] is True

    head = "b" * 40
    changelog += "\n## 2026-11-01 · Дополнение\n\nЕщё запись\n"
    second = await source_client.post(sync, headers=headers)
    assert second.status_code == 200, second.text
    result = second.json()
    assert result["cursor"] == head
    assert [record["created"] for record in result["records"]] == [False, True]
    assert UUID(result["records"][0]["revision_id"]) == UUID(
        first.json()["records"][0]["revision_id"]
    )

    await source_client.post("/internal/tick", headers=tick_headers(uuid4(), int(time())))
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
    engine = create_engine(migrated_schema)
    try:
        async with create_sessions(engine).begin() as session:
            job = await session.scalar(
                select(Job).where(Job.kind == source_sync.SOURCE_REFRESH_KIND)
            )
            assert job is not None and job.state is JobState.QUEUED
            assert job.available_at >= limited_at + timedelta(seconds=60)
            job.available_at = datetime.now(UTC)
    finally:
        await engine.dispose()

    recovered = await source_client.post(
        "/internal/tick", headers=tick_headers(uuid4(), int(time()))
    )
    assert recovered.json()["claimed"] == recovered.json()["succeeded"] == 2
    assert calls[-1].endswith(f"/contents/CHANGELOG.md?ref={head}")
    active = await source_client.get(f"{SOURCE_API}/{source_id}")
    assert active.json()["cursor"] == head
    revisions = await source_client.get(f"{SOURCE_API}/{source_id}/revisions")
    assert len(revisions.json()) == 3
    assert any(f"/blob/{head}/" in revision["url"] for revision in revisions.json())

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
    active = await source_client.get(f"{SOURCE_API}/{source_id}")
    assert active.json()["status"] == "paused" and active.json()["access"] == "revoked"
    assert active.json()["cursor"] == "c" * 40
    assert len((await source_client.get(f"{SOURCE_API}/{source_id}/revisions")).json()) == 3


@pytest.mark.postgres
async def test_feed_batch_is_discarded_if_editor_pauses_source_during_fetch(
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
        paused = await source_client.post(f"{SOURCE_API}/{source_id}/pause", headers=headers)
        assert paused.status_code == 200
        return ExternalResponse(
            status_code=200,
            headers={"content-type": "application/rss+xml"},
            body=b'<rss version="2.0"><channel><item><guid>news-01</guid><title>News</title>'
            b"<link>https://feed.example.test/entry</link></item></channel></rss>",
            url=feed_url,
            content_type="application/rss+xml",
        )

    monkeypatch.setattr(source_sync, "request_external", transport)
    interrupted = await source_client.post(f"{SOURCE_API}/{source_id}/sync", headers=headers)
    assert interrupted.status_code == 403
    value = (await source_client.get(f"{SOURCE_API}/{source_id}")).json()
    assert value["cursor"] is None and value["status"] == "paused"
