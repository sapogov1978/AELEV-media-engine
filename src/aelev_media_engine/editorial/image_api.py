import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from aelev_media_engine.editorial.development_cover import change_cover
from aelev_media_engine.editorial.forward_model_policy import draft_forwarded_source_policy
from aelev_media_engine.editorial.image_storage import ImageStorage, ImageStorageUnavailable
from aelev_media_engine.editorial.images import (
    IMAGE_MEDIA_TYPES,
    MAX_IMAGE_BYTES,
    InvalidDraftImage,
    attach_image,
    detach_image,
    get_draft_image,
    read_image,
    read_verified_image,
    validate_image,
)
from aelev_media_engine.editorial.models import DevelopmentCover, DraftImage, MaterialKind
from aelev_media_engine.editorial.original_photo import attach_original_photo
from aelev_media_engine.editorial.service import (
    DraftConflict,
    DraftNotFound,
    get_draft,
    get_draft_for_edit,
)
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Action, AuthorizationError, Principal, authorize
from aelev_media_engine.security.api import BearerCredentials, require_api_session
from aelev_media_engine.security.egress import ExternalRequestError
from aelev_media_engine.sources.editorial import require_editorial_photo_access
from aelev_media_engine.sources.schemas import SourceOperation
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
)

_MAX_REQUEST_BYTES = MAX_IMAGE_BYTES + 16 * 1024
type Version = Annotated[int, Query(ge=1, description="Текущая версия из карточки черновика.")]


class _ImageRequestTooLarge(MultiPartException):
    pass


class CoverView(BaseModel):
    version: int
    size: int | None


class DraftImageView(BaseModel):
    id: UUID
    media_type: str
    size: int
    sha256: str
    url: str


class DraftImageChange(BaseModel):
    version: int
    image: DraftImageView


def image_view(image: DraftImage) -> DraftImageView:
    return DraftImageView(
        id=image.id,
        media_type=image.media_type,
        size=image.size,
        sha256=image.sha256,
        url=f"/api/v1/content/{image.draft_id}/image?image_id={image.id}",
    )


async def _limited_stream(request: Request) -> AsyncGenerator[bytes, None]:
    read_size = 0
    try:
        async with asyncio.timeout(10):
            async for chunk in request.stream():
                read_size += len(chunk)
                if read_size > _MAX_REQUEST_BYTES:
                    raise _ImageRequestTooLarge("Максимальный размер файла — 5 МиБ")
                yield chunk
    except (TimeoutError, ClientDisconnect):
        raise MultiPartException("Загрузка файла прервана") from None


async def _upload(request: Request) -> tuple[bytes, str]:
    content_type = request.headers.get("Content-Type", "").partition(";")[0].strip().lower()
    if content_type != "multipart/form-data":
        raise HTTPException(415, "Выберите один файл изображения для загрузки")
    parser = MultiPartParser(request.headers, _limited_stream(request), max_files=1, max_fields=0)
    try:
        form = await parser.parse()
    except _ImageRequestTooLarge as error:
        raise HTTPException(413, str(error)) from None
    except MultiPartException:
        raise HTTPException(422, "Выберите один файл изображения") from None
    try:
        uploaded = form.get("image")
        if not isinstance(uploaded, UploadFile):
            raise HTTPException(422, "Выберите файл в поле image")
        content = await uploaded.read(MAX_IMAGE_BYTES + 1)
        if len(content) > MAX_IMAGE_BYTES:
            raise HTTPException(413, "Максимальный размер файла — 5 МиБ")
        media_type = await asyncio.to_thread(validate_image, content, uploaded.content_type)
        return content, media_type
    finally:
        await form.close()


def _require_storage(storage: ImageStorage | None) -> ImageStorage:
    if storage is None:
        raise ImageStorageUnavailable("Хранилище изображений не настроено")
    return storage


def build_image_router(
    sessions: async_sessionmaker[AsyncSession], storage: ImageStorage | None
) -> APIRouter:
    router = APIRouter(tags=["content"])
    image_path = "/api/v1/content/{draft_id}/image"
    cover_path = "/api/v1/settings/development-cover"

    @asynccontextmanager
    async def actor(
        request: Request, bearer: BearerCredentials, *, mutation: bool = False
    ) -> AsyncIterator[tuple[AsyncSession, Principal]]:
        try:
            async with sessions.begin() as session:
                _, principal = await require_api_session(
                    session, request, bearer, now=utc_now(), mutation=mutation
                )
                yield session, principal
        except (AuthorizationError, SourcePermissionDenied) as error:
            raise HTTPException(403, str(error)) from None
        except (DraftNotFound, SourceNotFound) as error:
            raise HTTPException(404, str(error)) from None
        except (DraftConflict, SourceConflict) as error:
            raise HTTPException(409, str(error)) from None
        except InvalidDraftImage as error:
            raise HTTPException(422, str(error)) from None
        except ImageStorageUnavailable as error:
            raise HTTPException(503, str(error)) from None
        except ExternalRequestError:
            raise HTTPException(503, "Фото исходного сообщения временно недоступно") from None

    def image_body(description: str) -> dict[str, object]:
        return {
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "required": ["image"],
                            "properties": {
                                "image": {
                                    "type": "string",
                                    "format": "binary",
                                    "description": description,
                                },
                            },
                        },
                    },
                },
            },
        }

    @router.get(cover_path, summary="Проверить обложку новостей разработки")
    async def get_cover(request: Request, bearer: BearerCredentials) -> CoverView:
        async with actor(request, bearer) as (session, principal):
            authorize(principal, Action.MANAGE_SETTINGS)
            cover = await session.get_one(DevelopmentCover, True)
            return CoverView(version=cover.version, size=cover.size)

    @router.put(
        cover_path,
        summary="Загрузить общую обложку новостей разработки",
        description="Выберите файл JPEG размером до 1 МБ. При первой загрузке укажите version=0.",
        openapi_extra=image_body("Одно изображение JPEG до 1 МБ."),
    )
    async def put_cover(
        request: Request,
        bearer: BearerCredentials,
        version: Annotated[int, Query(ge=0)],
    ) -> CoverView:
        async with actor(request, bearer, mutation=True) as (session, principal):
            authorize(principal, Action.MANAGE_SETTINGS)
            content, media_type = await _upload(request)
            cover = await change_cover(
                session, principal, _require_storage(storage), version, content, media_type
            )
            return CoverView(version=cover.version, size=cover.size)

    @router.get(
        cover_path + "/image",
        summary="Скачать текущую обложку",
        response_class=Response,
        responses={
            200: {"content": {"image/jpeg": {"schema": {"type": "string", "format": "binary"}}}}
        },
    )
    async def cover_image(
        request: Request, bearer: BearerCredentials, version: Version
    ) -> Response:
        async with actor(request, bearer) as (session, principal):
            authorize(principal, Action.MANAGE_SETTINGS)
            cover = await session.get_one(DevelopmentCover, True)
            if cover.version != version or not cover.sha256 or not cover.size:
                raise HTTPException(404, "Обложка не найдена. Обновите настройки.")
            content = await read_verified_image(
                _require_storage(storage), cover.object_key(cover.sha256), cover.size, cover.sha256
            )
        return Response(
            content,
            media_type="image/jpeg",
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    @router.put(
        image_path,
        summary="Прикрепить или заменить фото собственного или внешнего поста",
        openapi_extra=image_body("Одно изображение PNG или JPEG до 5 МиБ."),
    )
    async def put_image(
        draft_id: UUID, version: Version, request: Request, bearer: BearerCredentials
    ) -> DraftImageChange:
        async with actor(request, bearer, mutation=True) as (session, principal):
            image_storage = _require_storage(storage)
            content, media_type = await _upload(request)
            draft = await get_draft_for_edit(session, principal, draft_id)
            attachment = await attach_image(
                session,
                image_storage,
                draft,
                version=version,
                actor_id=principal.actor_id,
                content=content,
                media_type=media_type,
            )
            return DraftImageChange(version=draft.version, image=image_view(attachment))

    @router.post(image_path + "/original", summary="Получить фото исходного сообщения")
    async def import_original_image(
        draft_id: UUID, version: Version, request: Request, bearer: BearerCredentials
    ) -> DraftImageChange:
        async with actor(request, bearer, mutation=True) as (session, principal):
            image_storage = _require_storage(storage)
            draft = await get_draft(session, principal, draft_id, lock=False)
            if draft.kind is not MaterialKind.EXTERNAL:
                raise DraftConflict("Получить фото можно для внешнего поста")
            reference = (draft.source_revision_id, draft.request_id, draft.source_url)
            if draft.source_revision_id is not None:
                await require_editorial_photo_access(session, draft.source_revision_id)
            elif (
                await draft_forwarded_source_policy(
                    session,
                    request_id=draft.request_id,
                    source_url=draft.source_url,
                    operation=SourceOperation.STORE,
                )
                is None
            ):
                raise SourcePermissionDenied("Источник ограничивает хранение фото")
            draft = await get_draft_for_edit(session, principal, draft_id)
            if (draft.source_revision_id, draft.request_id, draft.source_url) != reference:
                raise DraftConflict("Черновик изменился. Откройте актуальную карточку.")
            if draft.version != version:
                current = await get_draft_image(session, draft_id)
                if current is None or not draft.version == current.draft_version == version + 1:
                    raise DraftConflict("Черновик изменился. Откройте актуальную карточку.")
            attachment = await attach_original_photo(
                session, image_storage, draft, version=version, actor_id=principal.actor_id
            )
            if attachment is None:
                raise DraftConflict("У исходного сообщения нет доступного фото PNG или JPEG")
            return DraftImageChange(version=draft.version, image=image_view(attachment))

    @router.get(
        image_path,
        summary="Скачать изображение черновика",
        response_class=Response,
        responses={
            200: {
                "content": {
                    mime: {"schema": {"type": "string", "format": "binary"}}
                    for mime in IMAGE_MEDIA_TYPES.values()
                }
            }
        },
    )
    async def download_image(
        draft_id: UUID, request: Request, bearer: BearerCredentials, image_id: UUID | None = None
    ) -> Response:
        async with actor(request, bearer) as (session, principal):
            await get_draft(session, principal, draft_id)
            image = await get_draft_image(session, draft_id)
            if image is None or (image_id is not None and image_id != image.id):
                raise HTTPException(404, "Изображение не найдено")
            content = await read_image(_require_storage(storage), image)
        return Response(
            content,
            media_type=image.media_type,
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    @router.delete(image_path, status_code=204, summary="Открепить изображение от поста")
    async def remove_image(
        draft_id: UUID, version: Version, request: Request, bearer: BearerCredentials
    ) -> Response:
        async with actor(request, bearer, mutation=True) as (session, principal):
            draft = await get_draft_for_edit(session, principal, draft_id)
            await detach_image(session, draft, version=version)
        return Response(status_code=204)

    return router
