from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, DraftRevision, Language, MaterialKind
from aelev_media_engine.jobs import EnqueuedJob, Lease, enqueue, utc_now
from aelev_media_engine.worker import InvalidJobPayload

FACT_CHECK_KIND = "editorial.fact_check"
_FIELDS = {"schema_version", "draft_id", "revision_id", "language"}
_INVALID = "Некорректные данные задачи фактчекинга"


def fact_check_on_request(draft: Draft) -> bool:
    return draft.kind is MaterialKind.DEVELOPMENT or draft.author_approved


@dataclass(frozen=True, slots=True)
class FactCheckJob:
    draft_id: UUID
    revision_id: UUID
    language: Language
    manual: bool = False


def parse_fact_check_job(lease: Lease) -> FactCheckJob:
    payload = lease.payload
    version = payload.get("schema_version")
    draft_id, revision_id, language = (
        payload.get(key) for key in ("draft_id", "revision_id", "language")
    )
    if (
        lease.kind != FACT_CHECK_KIND
        or set(payload) != _FIELDS
        or type(version) is not int
        or version not in {1, 2}
        or not isinstance(draft_id, str)
        or not isinstance(revision_id, str)
        or not isinstance(language, str)
    ):
        raise InvalidJobPayload(_INVALID)
    try:
        return FactCheckJob(
            UUID(draft_id), UUID(revision_id), Language(language), manual=version == 2
        )
    except ValueError:
        raise InvalidJobPayload(_INVALID) from None


async def enqueue_fact_check(
    session: AsyncSession,
    draft: Draft,
    revision: DraftRevision,
    *,
    manual: bool = False,
    retry_of: UUID | None = None,
) -> EnqueuedJob | None:
    if fact_check_on_request(draft) != manual:
        return None
    key = str(revision.id)
    if retry_of is not None:
        key = f"{key}:{retry_of}"
    return await enqueue(
        session,
        kind=FACT_CHECK_KIND,
        idempotency_key=key,
        payload={
            "schema_version": 2 if manual else 1,
            "draft_id": str(draft.id),
            "revision_id": str(revision.id),
            "language": revision.language.value,
        },
        now=utc_now() if manual else revision.created_at,
    )
