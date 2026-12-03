from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import json_request_body, read_json_request
from aelev_media_engine.editorial.service import DraftNotFound
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.approval import approve, get_preview, set_selection
from aelev_media_engine.publication.registry import (
    PlatformNotFound,
    PublicationConflict,
    create_platform,
    list_platforms,
    update_platform,
)
from aelev_media_engine.publication.schemas import (
    ApprovalView,
    ApproveInput,
    PlatformInput,
    PlatformUpdate,
    PlatformView,
    PublicationPreview,
    SelectionInput,
)
from aelev_media_engine.security.access import Action, AuthorizationError, Principal, authorize
from aelev_media_engine.security.api import BearerCredentials, require_api_session

_PLATFORM_EXAMPLE: dict[str, JsonValue] = {
    "name": "Редакционная площадка",
    "destinations": [
        {"language": "ru", "url": "https://platform.example/aelev-ru"},
        {"language": "sr-Latn", "url": "https://platform.example/aelev-sr"},
        {"language": "en", "url": "https://platform.example/aelev-en"},
    ],
}


def build_publication_router(sessions: async_sessionmaker[AsyncSession]) -> APIRouter:
    router = APIRouter(prefix="/api/v1")

    @asynccontextmanager
    async def editor(
        request: Request, bearer: BearerCredentials, action: Action, *, mutation: bool = False
    ) -> AsyncIterator[tuple[AsyncSession, Principal]]:
        try:
            async with sessions.begin() as session:
                _, principal = await require_api_session(
                    session, request, bearer, now=utc_now(), mutation=mutation
                )
                authorize(principal, action)
                yield session, principal
        except AuthorizationError as error:
            raise HTTPException(403, str(error)) from None
        except (PlatformNotFound, DraftNotFound) as error:
            raise HTTPException(404, str(error)) from None
        except PublicationConflict as error:
            raise HTTPException(409, str(error)) from None

    @router.get("/channels", tags=["channels"], summary="Площадки и их языковые назначения")
    async def channels(request: Request, bearer: BearerCredentials) -> list[PlatformView]:
        async with editor(request, bearer, Action.MANAGE_DESTINATIONS) as (session, principal):
            return [
                PlatformView.model_validate(platform)
                for platform in await list_platforms(session, principal)
            ]

    @router.post(
        "/channels",
        tags=["channels"],
        status_code=201,
        summary="Добавить площадку с тремя языковыми назначениями",
        openapi_extra=json_request_body(
            PlatformInput, examples={"platform": {"value": _PLATFORM_EXAMPLE}}
        ),
    )
    async def register(request: Request, bearer: BearerCredentials) -> PlatformView:
        async with editor(request, bearer, Action.MANAGE_DESTINATIONS, mutation=True) as (
            session,
            principal,
        ):
            data = await read_json_request(
                request, PlatformInput, invalid_detail="Проверьте адреса и языки назначений"
            )
            return PlatformView.model_validate(await create_platform(session, principal, data))

    @router.put(
        "/channels/{platform_id:uuid}",
        tags=["channels"],
        summary="Изменить площадку и доступность её назначений",
        description="Передайте текущую версию площадки в `expected_version` и её новые настройки.",
        openapi_extra=json_request_body(
            PlatformUpdate,
            examples={"platform": {"value": {**_PLATFORM_EXAMPLE, "expected_version": 1}}},
        ),
    )
    async def configure(
        request: Request, bearer: BearerCredentials, platform_id: UUID
    ) -> PlatformView:
        async with editor(request, bearer, Action.MANAGE_DESTINATIONS, mutation=True) as (
            session,
            principal,
        ):
            data = await read_json_request(
                request, PlatformUpdate, invalid_detail="Проверьте настройки площадки"
            )
            return PlatformView.model_validate(
                await update_platform(session, principal, platform_id, data)
            )

    @router.get(
        "/approvals/{draft_id:uuid}",
        tags=["approvals"],
        summary="Посмотреть тексты и языковые адреса публикации",
    )
    async def preview(
        request: Request, bearer: BearerCredentials, draft_id: UUID
    ) -> PublicationPreview:
        async with editor(request, bearer, Action.APPROVE_PUBLICATION) as (session, principal):
            return await get_preview(session, principal, draft_id)

    @router.put(
        "/approvals/{draft_id:uuid}/destinations",
        tags=["approvals"],
        summary="Выбрать площадки для публикации",
        description=(
            "В `platform_names` укажите названия площадок из предпросмотра, "
            "в `expected_version` передайте его `selection_version`. "
            "Пустой список снимает текущий выбор."
        ),
        openapi_extra=json_request_body(
            SelectionInput,
            examples={
                "editorial": {
                    "value": {"expected_version": 0, "platform_names": ["Редакционная площадка"]}
                }
            },
        ),
    )
    async def choose(
        request: Request, bearer: BearerCredentials, draft_id: UUID
    ) -> PublicationPreview:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            data = await read_json_request(
                request, SelectionInput, invalid_detail="Укажите выбранные площадки и версию выбора"
            )
            return await set_selection(session, principal, draft_id, data)

    @router.post(
        "/approvals/{draft_id:uuid}",
        tags=["approvals"],
        summary="Согласовать публикацию для точных назначений",
        description="После проверки текстов и адресов передайте `preview_token` из предпросмотра.",
        openapi_extra=json_request_body(ApproveInput),
    )
    async def confirm(request: Request, bearer: BearerCredentials, draft_id: UUID) -> ApprovalView:
        async with editor(request, bearer, Action.APPROVE_PUBLICATION, mutation=True) as (
            session,
            principal,
        ):
            data = await read_json_request(
                request, ApproveInput, invalid_detail="Укажите токен предпросмотра"
            )
            return await approve(
                session, principal, draft_id, expected_preview_token=data.expected_preview_token
            )

    return router
