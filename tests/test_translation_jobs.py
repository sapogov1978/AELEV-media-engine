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
from aelev_media_engine.jobs import EnqueuedJob, Lease, utc_now
from aelev_media_engine.worker import InvalidJobPayload


def _payload() -> JobPayload:
    return {
        "schema_version": 2,
        "draft_id": str(uuid4()),
        "original_revision_id": str(uuid4()),
        "target_language": "en",
        "approval_id": str(uuid4()),
    }


def _lease(payload: JobPayload) -> Lease:
    return Lease(uuid4(), TRANSLATION_KIND, payload, uuid4(), utc_now())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", True),
        ("schema_version", 1),
        ("schema_version", 3),
        ("draft_id", 34),
        ("original_revision_id", "no-uuid"),
        ("target_language", "invalid tag!"),
        ("expected_target_revision_id", []),
        ("approval_id", None),
        ("approval_id", "no-uuid"),
        ("text", "Unexpected content"),
    ],
)
def test_translation_parser_rejects_unsupported_data(field: str, value: JsonValue) -> None:
    payload = _payload()
    assert parse_translation_job(_lease(payload)).expected_target_revision_id is None
    payload[field] = value
    with pytest.raises(InvalidJobPayload):
        parse_translation_job(_lease(payload))


def test_legacy_translation_is_parsable_without_approval() -> None:
    payload = _payload()
    payload.pop("approval_id")
    with pytest.raises(InvalidJobPayload):
        parse_translation_job(_lease(payload))
    payload["schema_version"] = 1
    assert parse_translation_job(_lease(payload)).approval_id is None


@pytest.mark.postgres
async def test_translation_enqueue_is_idempotent_for_each_original_approval(
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    draft = Draft(id=uuid4(), language=Language.RU, working_languages=["ru", "sr-Latn", "en"])
    original = DraftRevision(id=uuid4(), draft_id=draft.id, language=Language.RU)
    fresh = DraftRevision(
        id=uuid4(), draft_id=draft.id, language=Language.EN, original_revision_id=original.id
    )
    stale = DraftRevision(
        id=uuid4(), draft_id=draft.id, language=Language.SR_LATN, original_revision_id=uuid4()
    )
    current = [original, fresh, stale]
    approval_id = uuid4()
    now = utc_now()

    async with database_sessions.begin() as session:
        (scheduled,) = await enqueue_translations(
            session, draft, original, current, approval_id=approval_id, now=now
        )
        assert scheduled.created
        stored = await session.get(Job, scheduled.id)
        assert stored is not None
        assert stored.idempotency_key == f"v2:{approval_id}:{original.id}:sr-Latn"
        assert stored.payload == {
            "schema_version": 2,
            "draft_id": str(draft.id),
            "original_revision_id": str(original.id),
            "target_language": "sr-Latn",
            "expected_target_revision_id": str(stale.id),
            "approval_id": str(approval_id),
        }
        assert parse_translation_job(_lease(stored.payload)) == TranslationJob(
            draft.id, original.id, Language.SR_LATN, stale.id, approval_id
        )
        assert await enqueue_translations(
            session, draft, original, current, approval_id=approval_id, now=now
        ) == [EnqueuedJob(scheduled.id, created=False)]

        later_approval = uuid4()
        (later,) = await enqueue_translations(
            session, draft, original, current, approval_id=later_approval, now=now
        )
        assert later.created and later.id != scheduled.id
        stored_later = await session.get(Job, later.id)
        assert stored_later is not None and stored_later.payload["approval_id"] == str(
            later_approval
        )

        stale.original_revision_id = original.id
        assert (
            await enqueue_translations(
                session, draft, original, current, approval_id=uuid4(), now=now
            )
            == []
        )
