"""Общая обложка новостей. Каждое вложение ссылается на конкретный файл."""

from hashlib import sha256
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.editorial.images import InvalidDraftImage
from aelev_media_engine.editorial.models import DevelopmentCover, Draft, DraftImage, MaterialKind
from aelev_media_engine.editorial.service import DraftConflict
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.models import PublicationApproval
from aelev_media_engine.security.access import Action, Principal, authorize, record_audit


def _attach(session: AsyncSession, draft: Draft, cover: DevelopmentCover) -> None:
    assert cover.author_id and cover.sha256 and cover.size
    draft.version += 1
    session.add(
        DraftImage(
            id=uuid4(),
            draft_id=draft.id,
            author_id=cover.author_id,
            media_type="image/jpeg",
            size=cover.size,
            sha256=cover.sha256,
            shared_cover=True,
            active=True,
            draft_version=draft.version,
            created_at=utc_now(),
        )
    )


async def attach_current_cover(session: AsyncSession, draft: Draft) -> None:
    cover = await session.get_one(DevelopmentCover, True, with_for_update={"read": True})
    if cover.version:
        _attach(session, draft, cover)
        await session.flush()


async def change_cover(
    session: AsyncSession,
    principal: Principal,
    storage: ImageStorage,
    version: int,
    content: bytes,
    media_type: str,
) -> DevelopmentCover:
    authorize(principal, Action.MANAGE_SETTINGS)
    if media_type != "image/jpeg" or len(content) > 1_000_000:
        raise InvalidDraftImage("Для общей обложки выберите файл JPEG до 1 МБ")
    digest = sha256(content).hexdigest()
    cover = await session.get_one(
        DevelopmentCover, True, with_for_update=True, populate_existing=True
    )
    if cover.sha256 == digest:
        return cover
    if cover.version != version:
        raise DraftConflict("Обложка уже изменилась. Обновите настройки.")
    await storage.put(DevelopmentCover.object_key(digest), content, media_type)
    cover.version += 1
    cover.author_id = principal.actor_id
    cover.sha256 = digest
    cover.size = len(content)
    # Блокируем черновики перед проверкой согласований, в том же порядке, что при выпуске.
    pending = (
        select(Draft)
        .where(
            Draft.kind == MaterialKind.DEVELOPMENT,
            Draft.archived_at.is_(None),
            Draft.deleted_at.is_(None),
            ~select(PublicationApproval.id)
            .where(
                PublicationApproval.draft_id == Draft.id,
                PublicationApproval.image_id.is_not(None),
            )
            .exists(),
        )
        .order_by(Draft.id)
    )
    ids = list(await session.scalars(pending.with_only_columns(Draft.id).with_for_update()))
    if ids:
        drafts = list(await session.scalars(pending.where(Draft.id.in_(ids))))
        if drafts:
            await session.execute(
                update(DraftImage)
                .where(DraftImage.draft_id.in_([draft.id for draft in drafts]), DraftImage.active)
                .values(active=False)
            )
            for draft in drafts:
                _attach(session, draft, cover)
    record_audit(
        session,
        actor_id=principal.actor_id,
        subject_id=principal.actor_id,
        action="development.cover_changed",
        now=utc_now(),
    )
    await session.flush()
    return cover
