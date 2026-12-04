from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.image_storage import ImageStorage, ImageStorageUnavailable
from aelev_media_engine.editorial.images import InvalidDraftImage, attach_image
from aelev_media_engine.editorial.models import Draft, DraftImage
from aelev_media_engine.security.egress import ExternalRequestError
from aelev_media_engine.source_adapters.runtime import OriginalPhotoReader, source_adapters
from aelev_media_engine.sources.editorial import require_editorial_photo_access
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
)


def _photo_reader(source_url: str) -> OriginalPhotoReader | None:
    return next(
        (
            photo
            for adapter in source_adapters().values()
            if (photo := adapter.original_photo) is not None and photo.accepts(source_url)
        ),
        None,
    )


async def read_original_photo(source_url: str | None) -> tuple[bytes, str] | None:
    if source_url is None or (reader := _photo_reader(source_url)) is None:
        return None
    return await reader.read(source_url)


async def attach_original_photo(
    session: AsyncSession,
    storage: ImageStorage,
    draft: Draft,
    *,
    version: int,
    actor_id: UUID,
) -> DraftImage | None:
    photo = await read_original_photo(draft.source_url)
    if photo is None:
        return None
    content, media_type = photo
    return await attach_image(
        session,
        storage,
        draft,
        version=version,
        actor_id=actor_id,
        content=content,
        media_type=media_type,
    )


async def attach_initial_original_photo(
    session: AsyncSession, storage: ImageStorage, draft: Draft, *, actor_id: UUID
) -> None:
    if draft.source_url is None or _photo_reader(draft.source_url) is None:
        return
    try:
        if draft.source_revision_id is not None:
            await require_editorial_photo_access(session, draft.source_revision_id)
        await attach_original_photo(
            session, storage, draft, version=draft.version, actor_id=actor_id
        )
    except (
        ExternalRequestError,
        ImageStorageUnavailable,
        InvalidDraftImage,
        SourceConflict,
        SourceNotFound,
        SourcePermissionDenied,
    ):
        # Редактор может повторить получение фото после создания черновика.
        return
