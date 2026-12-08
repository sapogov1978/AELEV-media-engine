from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_editorial_api import editorial_client as editorial_client
from test_editorial_translation import _accept_original, _request_own_release
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.editorial.models import Language
from aelev_media_engine.editorial.translation import TranslationRequest, TranslationResult
from aelev_media_engine.job_handlers import build_job_handlers
from aelev_media_engine.job_models import AttemptState, JobAttempt
from aelev_media_engine.jobs import Failure, utc_now
from aelev_media_engine.worker import run_batch

pytestmark = pytest.mark.postgres
_CONTENT = "/api/v1/content"
_TEXT = "Готовим редакционный обзор ликвидности."
_TRANSLATIONS = {
    Language.EN: "We are preparing an editorial review of liquidity.",
    Language.SR_LATN: "Pripremamo urednički pregled likvidnosti.",
}


class RecoveringProvider:
    provider = "controlled"

    def __init__(self) -> None:
        self.requests: list[TranslationRequest] = []

    async def translate(self, request: TranslationRequest) -> TranslationResult:
        self.requests.append(request)
        if len(self.requests) == 1:
            raise RuntimeError(f"Сбой при обработке {request.text}")
        return TranslationResult(
            target_language=request.target_language,
            text=_TRANSLATIONS[request.target_language],
        )


class WrongLanguageProvider:
    provider = "wrong-language"

    async def translate(self, request: TranslationRequest) -> TranslationResult:
        return TranslationResult(target_language=request.source_language, text=request.text)


async def _create_draft(client: AsyncClient, sessions: async_sessionmaker[AsyncSession]) -> str:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    created = await client.post(
        _CONTENT, headers=csrf(client), json={"language": "ru", "text": _TEXT}
    )
    assert created.status_code == 201, created.text
    url = f"{_CONTENT}/{created.json()['id']}"
    await _accept_original(client, sessions, url)
    await _request_own_release(client, created.json()["id"])
    return url


async def test_temporary_translation_failure_retries_without_recording_draft_text(
    editorial_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = editorial_client
    url = await _create_draft(client, database_sessions)
    provider = RecoveringProvider()
    handlers = build_job_handlers(provider)
    now = utc_now()

    first = await run_batch(database_sessions, handlers, clock=lambda: now)
    assert (first.claimed, first.succeeded, first.failed) == (2, 1, 1)
    request = provider.requests[0]
    assert request.model_dump(mode="json") == {
        "source_language": "ru",
        "target_language": request.target_language.value,
        "title": None,
        "text": _TEXT,
        "schema_version": 2,
        "prompt_version": "v4",
    }
    assert _TEXT not in repr(request)
    assert _TEXT not in caplog.text
    assert "TranslationProviderError" in caplog.text
    async with database_sessions() as session:
        failed_attempt = await session.scalar(
            select(JobAttempt).where(JobAttempt.state == AttemptState.RETRY)
        )
        assert failed_attempt is not None and failed_attempt.error_code == Failure.HANDLER_ERROR

    early = await run_batch(database_sessions, handlers, clock=lambda: now)
    assert early.claimed == 0
    retried = await run_batch(database_sessions, handlers, clock=lambda: now + timedelta(seconds=1))
    assert (retried.claimed, retried.succeeded, retried.failed) == (1, 1, 0)
    assert provider.requests[0] == provider.requests[-1]
    draft = (await client.get(url)).json()
    assert draft["version"] == 3
    assert {item["language"]: item["text"] for item in draft["revisions"]} == {
        "ru": _TEXT,
        **{language.value: text for language, text in _TRANSLATIONS.items()},
    }


async def test_wrong_result_language_never_creates_a_translation(
    editorial_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    client = editorial_client
    url = await _create_draft(client, database_sessions)
    now = utc_now()
    batch = await run_batch(
        database_sessions, build_job_handlers(WrongLanguageProvider()), clock=lambda: now
    )
    assert (batch.claimed, batch.succeeded, batch.failed) == (2, 0, 2)
    draft = (await client.get(url)).json()
    assert draft["version"] == 1
    assert [item["language"] for item in draft["revisions"]] == ["ru"]
