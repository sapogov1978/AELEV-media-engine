import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.material_policy import release_languages
from aelev_media_engine.editorial.models import Draft, DraftRevision, Language, MaterialKind
from aelev_media_engine.job_models import JobPayload
from aelev_media_engine.jobs import EnqueuedJob, Lease, enqueue
from aelev_media_engine.worker import InvalidJobPayload

TRANSLATION_KIND = "editorial.translate"
_SCHEMA_VERSION = 2
_OWN_RELEASE_VERSION = 3
_REQUIRED_FIELDS = {"schema_version", "draft_id", "original_revision_id", "target_language"}
_OPTIONAL_FIELD = "expected_target_revision_id"
_APPROVAL_FIELD = "approval_id"
_INVALID_PAYLOAD = "Некорректные данные задачи перевода"


@dataclass(frozen=True)
class TranslationJob:
    draft_id: UUID
    original_revision_id: UUID
    target_language: Language
    expected_target_revision_id: UUID | None = None
    approval_id: UUID | None = None
    own_release_token: str | None = None

    def _payload(self) -> JobPayload:
        if self.approval_id is None:
            raise ValueError("Для постановки задачи требуется согласование оригинала")
        expected = self.expected_target_revision_id
        payload: JobPayload = {
            "schema_version": _SCHEMA_VERSION,
            "draft_id": str(self.draft_id),
            "original_revision_id": str(self.original_revision_id),
            "target_language": self.target_language.value,
            _OPTIONAL_FIELD: str(expected) if expected is not None else None,
            _APPROVAL_FIELD: str(self.approval_id),
        }
        if self.own_release_token is not None:
            payload["schema_version"] = _OWN_RELEASE_VERSION
            payload["own_release_token"] = self.own_release_token
        return payload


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
        or version not in (1, _SCHEMA_VERSION, _OWN_RELEASE_VERSION)
        or not isinstance(language, str)
    ):
        raise InvalidJobPayload(_INVALID_PAYLOAD)
    required = _REQUIRED_FIELDS if version == 1 else _REQUIRED_FIELDS | {_APPROVAL_FIELD}
    token: str | None = None
    if version == _OWN_RELEASE_VERSION:
        required = required | {"own_release_token"}
        raw_token = payload.get("own_release_token")
        if not isinstance(raw_token, str) or not re.fullmatch(r"[a-f0-9]{64}", raw_token):
            raise InvalidJobPayload(_INVALID_PAYLOAD)
        token = raw_token
    if set(payload) - {_OPTIONAL_FIELD} != required:
        raise InvalidJobPayload(_INVALID_PAYLOAD)

    try:
        expected = payload.get(_OPTIONAL_FIELD)
        return TranslationJob(
            draft_id=_parse_uuid(payload["draft_id"]),
            original_revision_id=_parse_uuid(payload["original_revision_id"]),
            target_language=Language(language),
            expected_target_revision_id=_parse_uuid(expected) if expected is not None else None,
            approval_id=_parse_uuid(payload[_APPROVAL_FIELD]) if version != 1 else None,
            own_release_token=token,
        )
    except ValueError:
        raise InvalidJobPayload(_INVALID_PAYLOAD) from None


async def enqueue_translations(
    session: AsyncSession,
    draft: Draft,
    original: DraftRevision,
    current: list[DraftRevision],
    *,
    approval_id: UUID,
    now: datetime,
    added_languages: set[Language] | None = None,
    slot_key: str | None = None,
    own_release_token: str | None = None,
) -> list[EnqueuedJob]:
    """Поставить недостающие переводы выбранных языков для согласованного оригинала."""
    if (
        original.draft_id != draft.id
        or original.language != draft.language
        or original.original_revision_id is not None
    ):
        raise ValueError("Ожидается исходная ревизия черновика")
    if (draft.kind is MaterialKind.OWN) != (own_release_token is not None):
        raise ValueError("Для перевода собственного поста требуется команда выпуска")

    by_language = {revision.language: revision for revision in current}
    enqueued: list[EnqueuedJob] = []
    for language in release_languages(draft):
        if language == original.language:
            continue
        if added_languages is not None and language not in added_languages:
            continue
        target = by_language.get(language)
        if target is not None and target.original_revision_id == original.id:
            continue

        translation = TranslationJob(
            draft_id=draft.id,
            original_revision_id=original.id,
            target_language=language,
            expected_target_revision_id=target.id if target is not None else None,
            approval_id=approval_id,
            own_release_token=own_release_token,
        )
        enqueued.append(
            await enqueue(
                session,
                kind=TRANSLATION_KIND,
                idempotency_key=f"own:{own_release_token}:{language.value}"
                if own_release_token
                else (
                    f"v2:{approval_id}:{original.id}:{language.value}"
                    + (f":release:{draft.version}" if added_languages is not None else "")
                    + (f":slot:{slot_key}" if slot_key is not None else "")
                ),
                payload=translation._payload(),
                now=now,
            )
        )
    return enqueued
