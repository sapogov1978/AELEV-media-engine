from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, DraftRevision, Language, MaterialKind
from aelev_media_engine.jobs import Lease, enqueue
from aelev_media_engine.worker import InvalidJobPayload

FACT_CHECK_KIND = "editorial.fact_check"
_FIELDS = {"schema_version", "draft_id", "revision_id", "language"}
_INVALID = "Некорректные данные задачи фактчекинга"


@dataclass(frozen=True, slots=True)
class FactCheckJob:
    draft_id: UUID
    revision_id: UUID
    language: Language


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
        or version != 1
        or not isinstance(draft_id, str)
        or not isinstance(revision_id, str)
        or not isinstance(language, str)
    ):
        raise InvalidJobPayload(_INVALID)
    try:
        return FactCheckJob(UUID(draft_id), UUID(revision_id), Language(language))
    except ValueError:
        raise InvalidJobPayload(_INVALID) from None


async def enqueue_fact_check(session: AsyncSession, draft: Draft, revision: DraftRevision) -> None:
    if draft.kind is MaterialKind.DEVELOPMENT:
        return
    await enqueue(
        session,
        kind=FACT_CHECK_KIND,
        idempotency_key=str(revision.id),
        payload={
            "schema_version": 1,
            "draft_id": str(draft.id),
            "revision_id": str(revision.id),
            "language": revision.language.value,
        },
        now=revision.created_at,
    )
