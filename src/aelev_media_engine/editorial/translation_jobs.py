from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, DraftRevision, Language
from aelev_media_engine.job_models import Job, JobPayload, JobState
from aelev_media_engine.jobs import EnqueuedJob, IdempotencyConflict, Lease, enqueue, utc_now
from aelev_media_engine.worker import InvalidJobPayload

TRANSLATION_KIND = "editorial.translate"
_SCHEMA_VERSION = 1
_REQUIRED_FIELDS = {"schema_version", "draft_id", "original_revision_id", "target_language"}
_OPTIONAL_FIELD = "expected_target_revision_id"
_INVALID_PAYLOAD = "Некорректные данные задачи перевода"


@dataclass(frozen=True)
class TranslationJob:
    draft_id: UUID
    original_revision_id: UUID
    target_language: Language
    expected_target_revision_id: UUID | None = None

    def _payload(self) -> JobPayload:
        expected = self.expected_target_revision_id
        return {
            "schema_version": _SCHEMA_VERSION,
            "draft_id": str(self.draft_id),
            "original_revision_id": str(self.original_revision_id),
            "target_language": self.target_language.value,
            _OPTIONAL_FIELD: str(expected) if expected is not None else None,
        }


def _parse_uuid(value: object) -> UUID:
    if not isinstance(value, str):
        raise InvalidJobPayload(_INVALID_PAYLOAD)
    return UUID(value)


def parse_translation_job(lease: Lease) -> TranslationJob:
    payload = lease.payload
    version = payload.get("schema_version")
    language = payload.get("target_language")
    if (
        lease.kind != TRANSLATION_KIND
        or type(version) is not int
        or version != _SCHEMA_VERSION
        or not isinstance(language, str)
        or set(payload) - {_OPTIONAL_FIELD} != _REQUIRED_FIELDS
    ):
        raise InvalidJobPayload(_INVALID_PAYLOAD)

    try:
        expected = payload.get(_OPTIONAL_FIELD)
        return TranslationJob(
            draft_id=_parse_uuid(payload["draft_id"]),
            original_revision_id=_parse_uuid(payload["original_revision_id"]),
            target_language=Language(language),
            expected_target_revision_id=_parse_uuid(expected) if expected is not None else None,
        )
    except ValueError:
        raise InvalidJobPayload(_INVALID_PAYLOAD) from None


async def _reuse_job(session: AsyncSession, key: str, payload: JobPayload) -> EnqueuedJob | None:
    same_command = Job.idempotency_key == key
    same_payload = Job.payload == payload
    candidate = (
        await session.execute(
            select(Job.id, same_payload.label("same_payload"))
            .where(
                Job.kind == TRANSLATION_KIND,
                same_command | (Job.state.in_((JobState.QUEUED, JobState.RUNNING)) & same_payload),
            )
            .order_by(same_command.desc(), Job.created_at, Job.id)
            .limit(1)
        )
    ).one_or_none()
    if candidate is None:
        return None
    if not candidate.same_payload:
        raise IdempotencyConflict("У этой задачи уже есть другие данные")
    return EnqueuedJob(candidate.id, created=False)


async def enqueue_translations(
    session: AsyncSession,
    draft: Draft,
    original: DraftRevision,
    current: list[DraftRevision],
    *,
    request_id: UUID | None = None,
) -> list[EnqueuedJob]:
    """Поставить отсутствующие локализации в транзакции, удерживающей замок черновика."""
    if (
        original.draft_id != draft.id
        or original.language != draft.language
        or original.original_revision_id is not None
    ):
        raise ValueError("Ожидается исходная ревизия черновика")

    by_language = {revision.language: revision for revision in current}
    enqueued: list[EnqueuedJob] = []
    now = utc_now()
    for language in Language:
        if language == original.language:
            continue
        target = by_language.get(language)
        if target is not None and target.original_revision_id == original.id:
            continue

        translation = TranslationJob(
            draft.id, original.id, language, target.id if target is not None else None
        )
        payload = translation._payload()
        key = f"{original.id}:{language.value}"
        if request_id is not None:
            key = f"{key}:{request_id}"
            existing = await _reuse_job(session, key, payload)
            if existing is not None:
                enqueued.append(existing)
                continue

        enqueued.append(
            await enqueue(
                session, kind=TRANSLATION_KIND, idempotency_key=key, payload=payload, now=now
            )
        )
    return enqueued
