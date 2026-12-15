import re
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial.forward_model_policy import draft_forwarded_source_policy
from aelev_media_engine.editorial.material_policy import preserves_story_paragraphs
from aelev_media_engine.editorial.model_admission import ModelAdmission, record_model_admission
from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.editorial.review_models import EditorialReview, ReviewDecision
from aelev_media_engine.editorial.service import DraftNotFound
from aelev_media_engine.jobs import Lease, utc_now
from aelev_media_engine.publication.approval import get_preview
from aelev_media_engine.publication.schemas import DestinationText, PublicationPreview
from aelev_media_engine.publication.variants import save_variant
from aelev_media_engine.security.access import Action, permits, principal_for_actor
from aelev_media_engine.security.models import Actor
from aelev_media_engine.sources.editorial import get_editorial_source_for_model
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
)
from aelev_media_engine.worker import Handler, InvalidJobPayload, LostLease, PreparedHandler


class ShortText(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None
    text: str = Field(min_length=1, max_length=100_000)


class ShorteningProvider(Protocol):
    async def shorten(self, item: DestinationText, admit: ModelAdmission) -> ShortText | None: ...


async def _noop(_session: AsyncSession, _lease: Lease) -> None:
    pass


async def _current(
    session: AsyncSession, draft_id: UUID, destination_id: UUID, key: str
) -> tuple[Draft, PublicationPreview, DestinationText, tuple[tuple[UUID, int], ...]] | None:
    draft = await session.get(Draft, draft_id)
    if draft is None or draft.deleted_at is not None:
        return None
    actor = await session.scalar(
        select(Actor)
        .join(EditorialReview, EditorialReview.editor_id == Actor.id)
        .where(
            EditorialReview.draft_id == draft_id,
            EditorialReview.confirmed_explicitly,
            EditorialReview.decision == ReviewDecision.ACCEPTED,
            Actor.enabled,
        )
        .order_by(EditorialReview.created_at.desc(), EditorialReview.id.desc())
        .limit(1)
    )
    if not actor or not actor.enabled:
        return None
    principal = await principal_for_actor(session, actor)
    if not permits(principal, Action.APPROVE_PUBLICATION):
        return None
    policy: tuple[tuple[UUID, int], ...]
    if draft.source_revision_id:
        try:
            access = await get_editorial_source_for_model(
                session, draft.source_revision_id, draft_id=draft.id
            )
        except (SourceConflict, SourceNotFound, SourcePermissionDenied):
            return None
        policy = ((access.source.id, access.policy_version),)
    else:
        forwarded = await draft_forwarded_source_policy(
            session,
            request_id=draft.request_id,
            source_url=draft.source_url,
            article_url=draft.article_url,
        )
        if forwarded is None:
            return None
        policy = forwarded
    try:
        preview = await get_preview(session, principal, draft_id, lock_for_release=True)
    except DraftNotFound:
        return None
    if not preview.variants_allowed:
        return None
    item = next(
        (
            v
            for v in preview.destination_texts
            if v.destination_id == destination_id
            and v.fingerprint == key
            and v.state == "over_limit"
        ),
        None,
    )
    return (draft, preview, item, policy) if item else None


def build_shortening_handler(provider: ShorteningProvider) -> PreparedHandler:
    async def prepare(sessions: async_sessionmaker[AsyncSession], lease: Lease) -> Handler:
        try:
            draft_id = UUID(str(lease.payload["draft_id"]))
            target_id = UUID(str(lease.payload["destination_id"]))
            key = str(lease.payload["fingerprint"])
        except (ValueError, KeyError):
            raise InvalidJobPayload("Проверьте данные задачи сокращения") from None
        async with sessions.begin() as session:
            initial = await _current(session, draft_id, target_id, key)
        if initial is None:
            return _noop

        admitted = False

        async def admit() -> bool:
            nonlocal admitted
            async with sessions.begin() as session:
                current = await _current(session, draft_id, target_id, key)
                if current is None or current[3] != initial[3]:
                    return False
                admitted = await record_model_admission(
                    session, lease, action="publication.shorten_admitted", expires_at=None
                )
                return admitted

        remaining = (lease.expires_at - utc_now()).total_seconds()
        if remaining <= 0:
            raise LostLease
        result = await provider.shorten(initial[2], admit)
        if not admitted or result is None:
            return _noop

        async def apply(session: AsyncSession, _lease: Lease) -> None:
            current = await _current(session, draft_id, target_id, key)
            if current is None or current[3] != initial[3]:
                return
            draft, preview, item, _ = current
            if not preserves_story_paragraphs(draft.kind, item.text, result.text):
                raise ValueError("Сокращение должно сохранить четыре абзаца новости")
            numbers = r"\d+(?:[.,]\d+)*%?"
            if set(re.findall(numbers, f"{result.title or ''} {result.text}")) != set(
                re.findall(numbers, f"{item.title or ''} {item.text}")
            ):
                raise ValueError("Сокращение должно сохранять числа исходного текста")
            await save_variant(
                session, draft, preview, item, result.title, result.text, editor_id=None
            )

        return apply

    return PreparedHandler(prepare, wait_for_result=True)
