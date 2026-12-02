from datetime import timedelta
from uuid import uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.models import Draft, DraftRevision, Language
from aelev_media_engine.editorial.translation_jobs import (
    TRANSLATION_KIND,
    TranslationJob,
    enqueue_translations,
    parse_translation_job,
)
from aelev_media_engine.job_models import Job, JobPayload
from aelev_media_engine.jobs import EnqueuedJob, Failure, Lease, claim_next, fail, utc_now
from aelev_media_engine.worker import InvalidJobPayload


def _payload() -> JobPayload:
    return {
        "schema_version": 1,
        "draft_id": str(uuid4()),
        "original_revision_id": str(uuid4()),
        "target_language": "en",
    }


def _lease(payload: JobPayload) -> Lease:
    return Lease(uuid4(), TRANSLATION_KIND, payload, uuid4(), utc_now())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", True),
        ("schema_version", 2),
        ("draft_id", 34),
        ("original_revision_id", "no-uuid"),
        ("target_language", "sr-Cyrl"),
        ("expected_target_revision_id", []),
        ("text", "Unexpected content"),
    ],
)
def test_translation_parser_rejects_unsupported_data(field: str, value: JsonValue) -> None:
    payload = _payload()
    assert parse_translation_job(_lease(payload)).expected_target_revision_id is None
    payload[field] = value
    with pytest.raises(InvalidJobPayload):
        parse_translation_job(_lease(payload))


@pytest.mark.postgres
async def test_translation_enqueue_reuses_active_jobs_and_allows_terminal_retry(
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    draft = Draft(id=uuid4(), language=Language.RU)
    original = DraftRevision(id=uuid4(), draft_id=draft.id, language=Language.RU)
    fresh = DraftRevision(
        id=uuid4(), draft_id=draft.id, language=Language.EN, original_revision_id=original.id
    )
    stale = DraftRevision(
        id=uuid4(), draft_id=draft.id, language=Language.SR_LATN, original_revision_id=uuid4()
    )
    current = [original, fresh, stale]

    async with database_sessions.begin() as session:
        (scheduled,) = await enqueue_translations(session, draft, original, current)
        assert scheduled.created
        stored = await session.get(Job, scheduled.id)
        assert stored is not None
        key = f"{original.id}:sr-Latn"
        assert stored.idempotency_key == key
        assert stored.payload == {
            "schema_version": 1,
            "draft_id": str(draft.id),
            "original_revision_id": str(original.id),
            "target_language": "sr-Latn",
            "expected_target_revision_id": str(stale.id),
        }
        reuse = [EnqueuedJob(scheduled.id, created=False)]
        assert await enqueue_translations(session, draft, original, current) == reuse
        assert (
            await enqueue_translations(session, draft, original, current, request_id=uuid4())
            == reuse
        )

        lease = await claim_next(
            session, kinds=[TRANSLATION_KIND], now=utc_now(), lease_for=timedelta(minutes=1)
        )
        assert isinstance(lease, Lease)
        assert parse_translation_job(lease) == TranslationJob(
            draft.id, original.id, Language.SR_LATN, stale.id
        )
        await session.flush()
        assert (
            await enqueue_translations(session, draft, original, current, request_id=uuid4())
            == reuse
        )
        assert await fail(session, lease, now=utc_now(), failure=Failure.INVALID_PAYLOAD)
        await session.flush()
        assert await enqueue_translations(session, draft, original, current) == reuse

        request_id = uuid4()
        (retried,) = await enqueue_translations(
            session, draft, original, current, request_id=request_id
        )
        assert retried.created and retried.id != scheduled.id
        stored_retry = await session.get(Job, retried.id)
        assert stored_retry is not None and stored_retry.idempotency_key == f"{key}:{request_id}"
        assert await enqueue_translations(
            session, draft, original, current, request_id=request_id
        ) == [EnqueuedJob(retried.id, created=False)]

        stale.original_revision_id = original.id
        assert (
            await enqueue_translations(session, draft, original, current, request_id=uuid4()) == []
        )
