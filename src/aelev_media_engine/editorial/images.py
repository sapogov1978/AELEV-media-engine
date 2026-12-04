from hashlib import sha256
from io import BytesIO
from uuid import UUID, uuid4

from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.image_storage import ImageStorage, ImageStorageUnavailable
from aelev_media_engine.editorial.models import Draft, DraftImage, MaterialKind
from aelev_media_engine.editorial.service import DraftConflict
from aelev_media_engine.jobs import utc_now

MAX_IMAGE_BYTES = 5 * 1024 * 1024
_MAX_PIXELS = 8_000_000
IMAGE_MEDIA_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg"}


class InvalidDraftImage(ValueError):
    pass


def validate_image(content: bytes, media_type: str | None) -> str:
    if media_type is None or media_type not in IMAGE_MEDIA_TYPES.values():
        raise InvalidDraftImage("Выберите изображение PNG или JPEG")
    try:
        with Image.open(BytesIO(content), formats=list(IMAGE_MEDIA_TYPES)) as image:
            if IMAGE_MEDIA_TYPES.get(image.format or "") != media_type:
                raise InvalidDraftImage("Формат файла отличается от указанного типа")
            if image.width * image.height > _MAX_PIXELS:
                raise InvalidDraftImage("Изображение превышает 8 миллионов пикселей")
            if getattr(image, "n_frames", 1) != 1:
                raise InvalidDraftImage("Выберите изображение с одним кадром")
            image.verify()

        # Проверка структуры и полное чтение данных выявляют разные повреждения.
        with Image.open(BytesIO(content), formats=list(IMAGE_MEDIA_TYPES)) as image:
            image.load()
    except (OSError, SyntaxError, Image.DecompressionBombError):
        raise InvalidDraftImage("Не удалось прочитать изображение PNG или JPEG") from None
    return media_type


async def get_draft_image(session: AsyncSession, draft_id: UUID) -> DraftImage | None:
    images = await session.scalars(
        select(DraftImage).where(DraftImage.draft_id == draft_id, DraftImage.active.is_(True))
    )
    return images.one_or_none()


def require_own_post(draft: Draft) -> None:
    if draft.kind is not MaterialKind.OWN:
        raise DraftConflict("Прикреплять изображение можно к собственному посту")


def _require_image_post(draft: Draft) -> None:
    if draft.kind not in (MaterialKind.OWN, MaterialKind.EXTERNAL):
        raise DraftConflict("Изображения доступны для собственных и внешних постов")


def _check_version(draft: Draft, version: int) -> None:
    if draft.version != version:
        raise DraftConflict("Черновик уже изменился. Обновите версию и повторите запрос.")


async def attach_image(
    session: AsyncSession,
    storage: ImageStorage,
    draft: Draft,
    *,
    version: int,
    actor_id: UUID,
    content: bytes,
    media_type: str,
) -> DraftImage:
    _require_image_post(draft)
    current = await get_draft_image(session, draft.id)
    digest = sha256(content).hexdigest()
    if current is not None and current.sha256 == digest:
        if draft.version == version or draft.version == current.draft_version == version + 1:
            return current
    _check_version(draft, version)

    attachment = DraftImage(
        id=uuid4(),
        draft_id=draft.id,
        author_id=actor_id,
        media_type=media_type,
        size=len(content),
        sha256=digest,
        active=True,
        draft_version=draft.version + 1,
        created_at=utc_now(),
    )
    # После сбоя между S3 и PostgreSQL повтор кладёт те же байты по тому же ключу.
    await storage.put(attachment.object_key, content, media_type)
    if current is not None:
        current.active = False
        await session.flush()
    draft.version += 1
    session.add(attachment)
    return attachment


async def detach_image(session: AsyncSession, draft: Draft, *, version: int) -> None:
    _require_image_post(draft)
    _check_version(draft, version)
    current = await get_draft_image(session, draft.id)
    if current is not None:
        current.active = False
        draft.version += 1


async def read_image(storage: ImageStorage, image: DraftImage) -> bytes:
    content = await storage.get(image.object_key, image.size)
    if len(content) != image.size or sha256(content).hexdigest() != image.sha256:
        raise ImageStorageUnavailable("Контрольная сумма изображения не совпала")
    return content
