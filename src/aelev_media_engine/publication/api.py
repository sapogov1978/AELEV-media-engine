from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Set
from contextlib import asynccontextmanager
from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import Field, JsonValue
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import json_request_body, read_json_request
from aelev_media_engine.editorial.service import DraftNotFound
from aelev_media_engine.job_models import JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.approval import approve, get_preview, set_selection
from aelev_media_engine.publication.automatic_operator import (
    AutomaticDeliveryEntry,
    cancel_scheduled_automatic_destination,
    list_automatic_deliveries,
    reconcile_automatic_delivery,
)
from aelev_media_engine.publication.automatic_transport import (
    AutomaticDeliveryAdapter,
    PublicationURLVerifier,
)
from aelev_media_engine.publication.control_route_schemas import (
    ControlApprovalInput,
    ControlApprovalView,
    ControlRouteView,
)
from aelev_media_engine.publication.control_routes import (
    approve_control_route,
    read_control_approval,
    read_control_route,
    revoke_control_approval,
)
from aelev_media_engine.publication.control_worker import (
    control_delivery_state,
    enqueue_control_delivery,
    enqueue_control_reconciliation,
)
from aelev_media_engine.publication.delivery import get_manual_publication, get_pause, set_pause
from aelev_media_engine.publication.external_quota import (
    UnknownEditorialTimezone,
    read_external_quota,
    set_external_quota,
)
from aelev_media_engine.publication.manual_release import (
    ScheduleNotFound,
    cancel_manual_release,
    read_schedule,
    record_manual_result,
    set_schedule,
    start_manual_release,
)
from aelev_media_engine.publication.media_plan import InvalidPlanWindow, MediaPlan, read_media_plan
from aelev_media_engine.publication.registry import (
    InvalidPlatformAccount,
    PlatformAccountUnavailable,
    PlatformNotFound,
    PublicationConflict,
    create_platform,
    list_adapter_requests,
    list_platform_adapters,
    list_platforms,
    platform_views,
    update_platform,
)
from aelev_media_engine.publication.schemas import (
    AccountURL,
    AdapterRequestView,
    ApprovalView,
    ApproveInput,
    DeliveryPause,
    ExternalQuotaInput,
    ExternalQuotaView,
    Input,
    ManualPublication,
    ManualRelease,
    ManualResult,
    ManualRetry,
    PlatformAdapterView,
    PlatformInput,
    PlatformUpdate,
    PlatformView,
    PublicationPreview,
    ScheduledDestination,
    ScheduleInput,
    ScheduleView,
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
_SCHEDULE_PATH = "/distribution/{draft_id:uuid}/schedule"
_MANUAL_PATH = "/distribution/{draft_id:uuid}/destinations/{destination_id:uuid}/manual"


class ControlDeliveryView(ControlApprovalView):
    job_state: JobState | None


class ReconcileAutomaticInput(Input):
    publication_url: AccountURL | None = Field(
        default=None,
        description="HTTPS-ссылка на найденный пост в согласованном аккаунте",
    )


def build_publication_router(
    sessions: async_sessionmaker[AsyncSession],
    *,
    control_adapter_keys: Set[str] = frozenset(),
    automatic_adapter_keys: Set[str] = frozenset(),
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
    control_validators: Mapping[str, Callable[[str | None, str], str]] | None = None,
    controls_without_lookup: Set[str] = frozenset(),
    refresh_adapters: Callable[[], Awaitable[None]] | None = None,
) -> APIRouter:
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
        except (UnknownEditorialTimezone, InvalidPlatformAccount) as error:
            raise HTTPException(422, str(error)) from None
        except PlatformAccountUnavailable as error:
            raise HTTPException(503, str(error)) from None
        except (PlatformNotFound, DraftNotFound, ScheduleNotFound) as error:
            raise HTTPException(404, str(error)) from None
        except PublicationConflict as error:
            raise HTTPException(409, str(error)) from None

    @router.get("/content/media-plan", tags=["content"], summary="Медиаплан на 14 дней")
    async def media_plan(
        request: Request,
        bearer: BearerCredentials,
        start_date: Annotated[
            date | None,
            Query(
                description="Первый день плана. По умолчанию текущая дата редакции.",
            ),
        ] = None,
    ) -> MediaPlan:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS) as (session, principal):
            try:
                return await read_media_plan(
                    session,
                    principal,
                    start_date=start_date,
                    automatic_adapter_keys=automatic_adapter_keys,
                    automatic_adapters=automatic_adapters,
                )
            except InvalidPlanWindow as error:
                raise HTTPException(422, str(error)) from None

    @router.get("/channels", tags=["channels"], summary="Площадки и их языковые назначения")
    async def channels(request: Request, bearer: BearerCredentials) -> list[PlatformView]:
        async with editor(request, bearer, Action.MANAGE_DESTINATIONS) as (session, principal):
            return await platform_views(session, await list_platforms(session, principal))

    @router.get("/channels/adapters", tags=["channels"], summary="Адаптеры и поля доступа")
    async def adapters(request: Request, bearer: BearerCredentials) -> list[PlatformAdapterView]:
        async with editor(request, bearer, Action.MANAGE_DESTINATIONS) as (_, principal):
            return list_platform_adapters(principal)

    @router.get(
        "/channels/adapter-requests",
        tags=["channels"],
        summary="Посмотреть заявки на разработку адаптеров",
        description=(
            "В список входят активные площадки без адаптера. "
            "Заявка содержит адреса активных назначений площадки."
        ),
    )
    async def adapter_requests(
        request: Request, bearer: BearerCredentials
    ) -> list[AdapterRequestView]:
        async with editor(request, bearer, Action.MANAGE_DESTINATIONS) as (session, principal):
            return await list_adapter_requests(session, principal)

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
            platform = await create_platform(session, principal, data)
            result = (await platform_views(session, [platform]))[0]
        if refresh_adapters is not None:
            await refresh_adapters()
        return result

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
            platform = await update_platform(session, principal, platform_id, data)
            result = (await platform_views(session, [platform]))[0]
        if refresh_adapters is not None:
            await refresh_adapters()
        return result

    @router.get(
        "/channels/control-routes/{route_id:uuid}",
        tags=["channels"],
        summary="Посмотреть маршрут для контрольной публикации",
    )
    async def control_route(
        request: Request, bearer: BearerCredentials, route_id: UUID
    ) -> ControlRouteView:
        async with editor(request, bearer, Action.MANAGE_DESTINATIONS) as (session, principal):
            return await read_control_route(session, principal, route_id)

    @router.post(
        "/channels/control-routes/{route_id:uuid}/approvals",
        tags=["channels"],
        summary="Согласовать отдельную контрольную публикацию",
        description="Передайте токен маршрута из его карточки, текст и время контрольного выпуска.",
        openapi_extra=json_request_body(ControlApprovalInput),
    )
    async def approve_route_control(
        request: Request, bearer: BearerCredentials, route_id: UUID
    ) -> ControlApprovalView:
        async with editor(request, bearer, Action.APPROVE_PUBLICATION, mutation=True) as (
            session,
            principal,
        ):
            route = await read_control_route(session, principal, route_id)
            if route.adapter_key not in control_adapter_keys:
                raise PublicationConflict("Для контрольной отправки нужен подключённый адаптер")
            data = await read_json_request(
                request,
                ControlApprovalInput,
                invalid_detail="Проверьте маршрут, текст и время выпуска",
            )
            validate = (
                None if control_validators is None else control_validators.get(route.adapter_key)
            )
            if validate is not None:
                try:
                    validate(data.title, data.text)
                except ValueError as error:
                    raise HTTPException(422, str(error)) from None
            approved = await approve_control_route(session, principal, route_id, data)
            await enqueue_control_delivery(session, approved.id, scheduled_at=approved.scheduled_at)
            return approved

    @router.get(
        "/channels/control-routes/{route_id:uuid}/approvals/{approval_id:uuid}",
        tags=["channels"],
        summary="Посмотреть результат контрольной отправки",
    )
    async def control_result(
        request: Request, bearer: BearerCredentials, route_id: UUID, approval_id: UUID
    ) -> ControlDeliveryView:
        async with editor(request, bearer, Action.APPROVE_PUBLICATION) as (session, principal):
            approval = await read_control_approval(session, principal, route_id, approval_id)
            return ControlDeliveryView(
                **approval.model_dump(),
                job_state=await control_delivery_state(session, approval_id),
            )

    @router.delete(
        "/channels/control-routes/{route_id:uuid}/approvals/{approval_id:uuid}",
        tags=["channels"],
        status_code=204,
        summary="Отозвать согласование до начала контрольной отправки",
    )
    async def revoke_route_control(
        request: Request, bearer: BearerCredentials, route_id: UUID, approval_id: UUID
    ) -> Response:
        async with editor(request, bearer, Action.APPROVE_PUBLICATION, mutation=True) as (
            session,
            principal,
        ):
            await revoke_control_approval(session, principal, route_id, approval_id)
        return Response(status_code=204)

    @router.post(
        "/channels/control-routes/{route_id:uuid}/approvals/{approval_id:uuid}/reconcile",
        tags=["channels"],
        status_code=202,
        summary="Возобновить сверку начатой контрольной отправки",
    )
    async def reconcile_route_control(
        request: Request, bearer: BearerCredentials, route_id: UUID, approval_id: UUID
    ) -> ControlDeliveryView:
        async with editor(request, bearer, Action.APPROVE_PUBLICATION, mutation=True) as (
            session,
            principal,
        ):
            approval = await read_control_approval(session, principal, route_id, approval_id)
            await enqueue_control_reconciliation(
                session,
                approval_id,
                adapter_keys=control_adapter_keys,
                without_lookup=controls_without_lookup,
            )
            return ControlDeliveryView(
                **approval.model_dump(),
                job_state=await control_delivery_state(session, approval_id),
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
            return await get_preview(
                session,
                principal,
                draft_id,
                automatic_adapter_keys=automatic_adapter_keys,
                automatic_adapters=automatic_adapters,
            )

    @router.put(
        "/approvals/{draft_id:uuid}/destinations",
        tags=["approvals"],
        summary="Выбрать площадки для публикации",
        description=(
            "В `platform_names` укажите названия площадок из предпросмотра, "
            "в `expected_version` передайте его `selection_version`. "
            "В automatic_routes можно указать пару ID аккаунта и маршрута "
            "из available_automatic_routes. Остальные аккаунты публикуются вручную."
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
            return await set_selection(
                session,
                principal,
                draft_id,
                data,
                automatic_adapter_keys=automatic_adapter_keys,
                automatic_adapters=automatic_adapters,
            )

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
                session,
                principal,
                draft_id,
                expected_preview_token=data.expected_preview_token,
                automatic_adapter_keys=automatic_adapter_keys,
                automatic_adapters=automatic_adapters,
            )

    @router.get(
        "/distribution/pause", tags=["distribution"], summary="Проверить общую паузу публикаций"
    )
    async def pause_state(request: Request, bearer: BearerCredentials) -> DeliveryPause:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS) as (session, principal):
            return await get_pause(session, principal)

    @router.put(
        "/distribution/pause",
        tags=["distribution"],
        summary="Приостановить или возобновить выпуск",
        openapi_extra=json_request_body(
            DeliveryPause,
            examples={
                "pause": {"summary": "Приостановить", "value": {"paused": True}},
                "resume": {"summary": "Возобновить", "value": {"paused": False}},
            },
        ),
    )
    async def change_pause(request: Request, bearer: BearerCredentials) -> DeliveryPause:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            data = await read_json_request(
                request, DeliveryPause, invalid_detail="Укажите paused со значением true или false"
            )
            return await set_pause(session, principal, data)

    @router.get(
        "/distribution/external-quota",
        tags=["distribution"],
        summary="Посмотреть лимит внешней очереди и текущий расход",
    )
    async def external_quota(request: Request, bearer: BearerCredentials) -> ExternalQuotaView:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS) as (session, principal):
            return await read_external_quota(session, principal)

    @router.put(
        "/distribution/external-quota",
        tags=["distribution"],
        summary="Установить лимит внешней очереди и часовой пояс редакции",
        openapi_extra=json_request_body(
            ExternalQuotaInput,
            examples={"editorial": {"value": {"daily_limit": 5, "timezone": "Europe/Belgrade"}}},
        ),
    )
    async def update_external_quota(
        request: Request, bearer: BearerCredentials
    ) -> ExternalQuotaView:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            data = await read_json_request(
                request,
                ExternalQuotaInput,
                invalid_detail="Укажите целое количество выпусков от нуля и часовой пояс IANA",
            )
            return await set_external_quota(session, principal, data)

    @router.get(
        _SCHEDULE_PATH,
        tags=["distribution"],
        summary="Посмотреть расписание, срок актуальности и результаты отправок",
    )
    async def scheduled(
        request: Request, bearer: BearerCredentials, draft_id: UUID
    ) -> ScheduleView:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS) as (session, principal):
            return await read_schedule(session, principal, draft_id)

    @router.get(
        "/distribution/{draft_id:uuid}/automatic",
        tags=["distribution"],
        summary="Посмотреть автоматические отправки и результаты по аккаунтам",
    )
    async def automatic_deliveries(
        request: Request, bearer: BearerCredentials, draft_id: UUID
    ) -> list[AutomaticDeliveryEntry]:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS) as (session, principal):
            return await list_automatic_deliveries(session, principal, draft_id)

    @router.post(
        "/distribution/{draft_id:uuid}/automatic/{intent_id:uuid}/reconcile",
        tags=["distribution"],
        status_code=202,
        summary="Продолжить сверку начатой автоматической отправки",
        description=(
            "Можно приложить ссылку на пост, который вы нашли в согласованном аккаунте. "
            "Сервис проверит ссылку через API подключённой площадки."
        ),
        openapi_extra=json_request_body(
            ReconcileAutomaticInput,
            required=False,
            examples={
                "lookup": {"summary": "Сверить результат без ссылки", "value": {}},
                "publication": {
                    "summary": "Проверить найденный пост",
                    "value": {"publication_url": "https://social.example/@aelev/12345"},
                },
            },
        ),
    )
    async def reconcile_automatic(
        request: Request, bearer: BearerCredentials, draft_id: UUID, intent_id: UUID
    ) -> AutomaticDeliveryEntry:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            data = await read_json_request(
                request,
                ReconcileAutomaticInput,
                invalid_detail="Укажите HTTPS-ссылку на опубликованный пост",
                allow_empty=True,
            )
            return await reconcile_automatic_delivery(
                session,
                principal,
                draft_id,
                intent_id,
                adapter_keys=frozenset(automatic_adapter_keys),
                publication_url=data.publication_url,
                evidence_adapter_keys=frozenset(
                    key
                    for key, adapter in (automatic_adapters or {}).items()
                    if key in automatic_adapter_keys and isinstance(adapter, PublicationURLVerifier)
                ),
            )

    @router.delete(
        "/distribution/{draft_id:uuid}/destinations/{destination_id:uuid}/automatic",
        tags=["distribution"],
        status_code=204,
        summary="Отменить ещё не начатую автоматическую отправку",
    )
    async def cancel_automatic(
        request: Request, bearer: BearerCredentials, draft_id: UUID, destination_id: UUID
    ) -> Response:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            await cancel_scheduled_automatic_destination(
                session, principal, draft_id, destination_id
            )
        return Response(status_code=204)

    @router.put(
        _SCHEDULE_PATH,
        tags=["distribution"],
        summary="Подготовить пост к выпуску",
        description=(
            "Возьмите approval_id из approval.id в согласованном предпросмотре. "
            "Для собственного поста укажите дату и время с часовым поясом. "
            "Для внешнего материала и новости разработки достаточно согласования и даты источника."
        ),
        openapi_extra=json_request_body(ScheduleInput),
    )
    async def schedule_release(
        request: Request, bearer: BearerCredentials, draft_id: UUID
    ) -> ScheduleView:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            data = await read_json_request(
                request,
                ScheduleInput,
                invalid_detail="Проверьте согласование и часовой пояс даты",
            )
            return await set_schedule(session, principal, draft_id, data)

    @router.get(
        _MANUAL_PATH,
        tags=["distribution"],
        summary="Предпросмотр согласованного материала для аккаунта",
        description=(
            "Возьмите destination_id из списка targets в предпросмотре согласования. "
            "Ответ содержит материал на языке выбранного аккаунта. "
            "Во время общей паузы или после изменения согласованного материала возвращается 409."
        ),
        responses={
            409: {"description": "Пауза, устаревшее согласование или неподтверждённое назначение"}
        },
    )
    async def manual_package(
        request: Request,
        response: Response,
        bearer: BearerCredentials,
        draft_id: UUID,
        destination_id: UUID,
    ) -> ManualPublication:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS) as (session, principal):
            package = await get_manual_publication(session, principal, draft_id, destination_id)
        response.headers["Cache-Control"] = "private, no-store"
        return package

    @router.post(
        _MANUAL_PATH,
        tags=["distribution"],
        summary="Начать ручной выпуск для выбранного аккаунта",
        description=(
            "Выберите языковой аккаунт из расписания. Сервис проверит время собственного поста "
            "или срок и квоту внешней очереди, затем закрепит попытку и вернёт материалы."
        ),
    )
    async def begin_release(
        request: Request,
        response: Response,
        bearer: BearerCredentials,
        draft_id: UUID,
        destination_id: UUID,
    ) -> ManualRelease:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            release = await start_manual_release(session, principal, draft_id, destination_id)
        response.headers["Cache-Control"] = "private, no-store"
        return release

    @router.post(
        _MANUAL_PATH + "/retry",
        tags=["distribution"],
        summary="Повторить выпуск после подтверждения отсутствия поста",
        description="Укажите ID последней попытки. Сервис проверит действующее согласование.",
        openapi_extra=json_request_body(ManualRetry),
    )
    async def retry_release(
        request: Request,
        response: Response,
        bearer: BearerCredentials,
        draft_id: UUID,
        destination_id: UUID,
    ) -> ManualRelease:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            data = await read_json_request(
                request, ManualRetry, invalid_detail="Укажите ID последней попытки выпуска"
            )
            release = await start_manual_release(
                session, principal, draft_id, destination_id, retry_from_id=data.attempt_id
            )
        response.headers["Cache-Control"] = "private, no-store"
        return release

    @router.put(
        _MANUAL_PATH,
        tags=["distribution"],
        summary="Зафиксировать результат ручного выпуска",
        description=(
            "Укажите attempt_id из расписания. При published добавьте ссылку на размещённый пост. "
            "Выберите not_published только после проверки, что пост отсутствует."
        ),
        openapi_extra=json_request_body(ManualResult),
    )
    async def save_result(
        request: Request, bearer: BearerCredentials, draft_id: UUID, destination_id: UUID
    ) -> ScheduledDestination:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            data = await read_json_request(
                request, ManualResult, invalid_detail="Укажите попытку и подтверждённый результат"
            )
            return await record_manual_result(session, principal, draft_id, destination_id, data)

    @router.delete(
        _MANUAL_PATH,
        tags=["distribution"],
        status_code=204,
        summary="Отменить ещё не начатый ручной выпуск для аккаунта",
    )
    async def cancel_release(
        request: Request, bearer: BearerCredentials, draft_id: UUID, destination_id: UUID
    ) -> Response:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            await cancel_manual_release(session, principal, draft_id, destination_id)
        return Response(status_code=204)

    return router
