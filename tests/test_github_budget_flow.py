from collections.abc import Awaitable, Callable
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import UUID

import pytest
from conftest import github_repository_html
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_source_provider_flow import INTERNAL_API, _editor
from test_source_provider_flow import source_client as source_client

from aelev_media_engine import source_sync
from aelev_media_engine.job_handlers import JOB_HANDLERS
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalResponse
from aelev_media_engine.source_adapters.contracts import SourceRateLimited
from aelev_media_engine.source_adapters.github.budget import (
    MAX_PUBLIC_GITHUB_REQUESTS_PER_HOUR,
    GitHubRequestBudget,
)
from aelev_media_engine.source_polling import enqueue_due_polls
from aelev_media_engine.sources.service import get_source
from aelev_media_engine.worker import run_batch


@pytest.mark.postgres
async def test_public_source_registration_and_poll_run_during_github_api_limit(
    source_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    sha = "a" * 40

    async def transport(
        scope: CredentialScope,
        endpoint: str,
        *,
        before_request: Callable[[], Awaitable[None]] | None = None,
        **_options: object,
    ) -> ExternalResponse:
        assert scope.provider == "github"
        if before_request is not None:
            await before_request()
        calls.append(endpoint)
        address = urlsplit(endpoint)
        if address.hostname == "raw.githubusercontent.com":
            assert before_request is None
            changelog = b"# Changelog\n\n## 2026-12-01\n\nInitial release\n"
            return ExternalResponse(200, "text/plain", {}, changelog, endpoint)
        assert address.hostname == "github.com" and before_request is None
        _, owner, name, *branch = address.path.split("/")
        page = github_repository_html(
            120 if name == "existing" else 121,
            owner,
            name,
            "main",
            sha,
            explicit_branch=bool(branch),
        )
        return ExternalResponse(200, "text/html", {}, page, endpoint)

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
    for _ in range(MAX_PUBLIC_GITHUB_REQUESTS_PER_HOUR):
        await budget.reserve()
    pause = utc_now() + timedelta(hours=1)
    await budget.defer_until(pause)

    added = await source_client.post(
        INTERNAL_API, headers=headers, json={"url": "https://github.com/aelev/new-repository"}
    )
    assert added.status_code == 201, added.text
    assert len(calls) == 4
    listed = (await source_client.get(INTERNAL_API)).json()
    assert {item["id"] for item in listed} == {source_id, added.json()["id"]}

    with pytest.raises(SourceRateLimited) as discovery:
        await source_sync.discover_repositories(database_sessions, "aelev", adapter="github")
    assert discovery.value.retry_at == pause
    result = await run_batch(
        database_sessions, JOB_HANDLERS, max_jobs=1, schedule_due=enqueue_due_polls
    )
    assert result.claimed == result.succeeded == 1
    assert calls == [
        "https://github.com/aelev/existing",
        f"https://raw.githubusercontent.com/aelev/existing/{sha}/CHANGELOG.md",
        "https://github.com/aelev/new-repository",
        f"https://raw.githubusercontent.com/aelev/new-repository/{sha}/CHANGELOG.md",
        "https://github.com/aelev/existing/tree/refs/heads/main",
        f"https://raw.githubusercontent.com/aelev/existing/{sha}/CHANGELOG.md",
    ]
    async with database_sessions() as session:
        source = await get_source(session, UUID(source_id))
        assert source.cursor == sha and source.initial_completed_at is not None
