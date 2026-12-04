import base64
import json
from collections.abc import Awaitable, Callable

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_source_provider_flow import INTERNAL_API, _editor
from test_source_provider_flow import source_client as source_client

from aelev_media_engine import source_sync
from aelev_media_engine.job_handlers import JOB_HANDLERS
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalResponse
from aelev_media_engine.source_adapters.contracts import SourceRateLimited
from aelev_media_engine.source_adapters.github.budget import (
    MAX_PUBLIC_GITHUB_REQUESTS_PER_HOUR,
    GitHubRequestBudget,
)
from aelev_media_engine.source_polling import enqueue_due_polls
from aelev_media_engine.worker import run_batch


@pytest.mark.postgres
async def test_registration_and_worker_share_github_budget(
    source_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def transport(
        scope: CredentialScope,
        endpoint: str,
        *,
        before_request: Callable[[], Awaitable[None]] | None = None,
        **_options: object,
    ) -> ExternalResponse:
        assert scope.provider == "github"
        assert before_request is not None
        await before_request()
        calls.append(endpoint)
        payload: dict[str, object]
        if "/contents/" in endpoint:
            content = b"# Changelog\n"
            payload = {
                "type": "file",
                "path": "CHANGELOG.md",
                "size": len(content),
                "encoding": "base64",
                "content": base64.b64encode(content).decode(),
            }
        else:
            existing = endpoint.endswith("/existing")
            payload = {
                "id": 120 if existing else 121,
                "name": "existing" if existing else "new-repository",
                "owner": {"login": "aelev"},
                "private": False,
                "default_branch": "main",
            }
        return ExternalResponse(200, "application/json", {}, json.dumps(payload).encode(), endpoint)

    monkeypatch.setattr(source_sync, "request_external", transport)
    headers = await _editor(source_client)
    response = await source_client.post(
        INTERNAL_API, headers=headers, json={"url": "https://github.com/aelev/existing"}
    )
    assert response.status_code == 201, response.text
    source_id = response.json()["id"]
    assert len(calls) == 2
    enabled = await source_client.put(
        f"{INTERNAL_API}/{source_id}/enabled", headers=headers, json={"enabled": True}
    )
    assert enabled.status_code == 200, enabled.text

    budget = GitHubRequestBudget(database_sessions)
    for _ in range(MAX_PUBLIC_GITHUB_REQUESTS_PER_HOUR - 3):
        await budget.reserve()

    blocked = await source_client.post(
        INTERNAL_API, headers=headers, json={"url": "https://github.com/aelev/new-repository"}
    )
    assert blocked.status_code == 503 and int(blocked.headers["Retry-After"]) > 0, blocked.text
    assert len(calls) == 3 and calls[-1].endswith("/new-repository")
    listed = (await source_client.get(INTERNAL_API)).json()
    assert [item["id"] for item in listed] == [source_id]

    with pytest.raises(SourceRateLimited):
        await source_sync.discover_repositories(database_sessions, "aelev", adapter="github")
    result = await run_batch(database_sessions, JOB_HANDLERS, schedule_due=enqueue_due_polls)
    assert result.claimed == result.failed == 1
    assert len(calls) == 3
    async with database_sessions() as session:
        poll = await session.scalar(select(Job).where(Job.kind == source_sync.SOURCE_REFRESH_KIND))
        assert poll is not None and poll.state is JobState.QUEUED
        assert poll.available_at > utc_now()
