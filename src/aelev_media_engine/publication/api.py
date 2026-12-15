from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Set
from contextlib import asynccontextmanager
from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, JsonValue
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import (
    PAGE_RESPONSES,
    RequestedTotal,
    json_request_body,
    read_json_request,
)
from aelev_media_engine.editorial.models import MaterialKind
from aelev_media_engine.editorial.service import DraftConflict, DraftNotFound, get_draft_for_change
from aelev_media_engine.job_models import JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.approval import (
    approve,
    get_preview,
    requeue_expired_post,
    set_development_channel,
    set_selection,
)
from aelev_media_engine.publication.automatic_operator import (
    AutomaticDeliveryEntry,
    automatic_attempt_adapters,
    cancel_scheduled_automatic_destination,
    confirm_automatic_delivery,
    list_automatic_deliveries,
    reconcile_automatic_delivery,
    retry_one_delivery,
    retry_rejected_deliveries,
    retryable_intents,
)
from aelev_media_engine.publication.automatic_schedule import dispatch_publication_now
from aelev_media_engine.publication.automatic_transport import (
    AutomaticDeliveryAdapter,
    PublicationURLVerifier,
    editor_confirms_delivery,
)
from aelev_media_engine.publication.automatic_worker import AUTOMATIC_DELIVERY_KIND
from aelev_media_engine.publication.control_route_schemas import (
    ControlApprovalInput,
    ControlApprovalView,
    ControlRouteView,
)
from aelev_media_engine.publication.control_routes import (
    approve_control_route,
    confirm_control_publication,
    read_control_approval,
    read_control_route,
    read_route_control_approval,
    revoke_control_approval,
    start_new_control_test,
)
from aelev_media_engine.publication.control_transport import REJECTION_MESSAGES
from aelev_media_engine.publication.control_worker import (
    CONTROL_DELIVERY_KIND,
    control_delivery_state,
    dispatch_control_now,
    enqueue_control_delivery,
    enqueue_control_reconciliation,
)
from aelev_media_engine.publication.delivery import get_pause, set_pause
from aelev_media_engine.publication.expired import ExpiredPost, list_expired_posts
from aelev_media_engine.publication.external_planning import reserve_urgent_external
from aelev_media_engine.publication.external_quota import (
    UnknownEditorialTimezone,
    development_quota,
    read_external_quota,
    set_external_quota,
)
from aelev_media_engine.publication.feed import PostFeed, read_post_feed
from aelev_media_engine.publication.media_plan import (
    InvalidPlanWindow,
    MediaPlan,
    PlanPlatform,
    plan_platforms,
    read_media_plan,
)
from aelev_media_engine.publication.registry import (
    InvalidPlatformAccount,
    PlatformAccountUnavailable,
    PlatformNotFound,
    PublicationConflict,
    PublicationDeferred,
    create_platform,
    delete_platform,
    list_adapter_requests,
    list_platform_adapters,
    list_platforms,
    platform_views,
    update_platform,
)
from aelev_media_engine.publication.schedule import (
    ScheduleNotFound,
    ScheduleSummary,
    read_schedule,
    schedule_list,
    set_schedule,
)
from aelev_media_engine.publication.schemas import (
    AccountURL,
    AdapterRequestView,
    ApprovalView,
    ApproveInput,
    ChannelSelectionInput,
    DeliveryPause,
    DestinationText,
    DevelopmentQuotaInput,
    DevelopmentQuotaView,
    ExternalPlanView,
    ExternalQuotaInput,
    ExternalQuotaView,
    Input,
    OwnReleaseView,
    PlatformAdapterView,
    PlatformInput,
    PlatformUpdate,
    PlatformView,
    PreviewToken,
    PublicationPreview,
    ScheduleInput,
    ScheduleView,
    SelectionInput,
)
from aelev_media_engine.publication.variants import approve_destination_text
from aelev_media_engine.security.access import Action, AuthorizationError, Principal, authorize
from aelev_media_engine.security.api import BearerCredentials, require_api_session
from aelev_media_engine.worker import JobHandler

_PLATFORM_EXAMPLE: dict[str, JsonValue] = {
    "name": "Редакционная площадка",
    "destinations": [
        {"language": "ru", "url": "https://platform.example/aelev-ru"},
    ],
}
_SCHEDULE_PATH = "/distribution/{draft_id:uuid}/schedule"


class ControlDeliveryView(ControlApprovalView):
    job_state: JobState | None


class ControlRoutePanelView(BaseModel):
    route: ControlRouteView
    approval: ControlDeliveryView | None
    adapter_available: bool
    editor_confirms: bool


class AutomaticDeliveryPanelEntry(AutomaticDeliveryEntry):
    rejection_message: str | None
    can_retry: bool
    can_reconcile: bool
    can_verify_link: bool
    can_confirm: bool


class CancelDestinationsInput(Input):
    approval_id: UUID
    destination_ids: frozenset[UUID] = Field(min_length=1)


class ConfirmAutomaticInput(Input):
    attempt_id: UUID
    send_number: int = Field(ge=1, strict=True)


class ReconcileAutomaticInput(Input):
    publication_url: AccountURL | None = Field(
        default=None,
        description="HTTPS-ссылка на найденный пост в согласованном аккаунте",
    )


class RequeuePostInput(Input):
    approval_id: UUID


class DestinationTextInput(Input):
    fingerprint: PreviewToken
    title: str | None = Field(default=None, max_length=1000)
    text: str = Field(min_length=1, max_length=100_000)
    preview_only: bool = False


class UrgentExternalInput(Input):
    expected_preview_token: PreviewToken


def build_publication_router(
    sessions: async_sessionmaker[AsyncSession],
    *,
    control_adapter_keys: Set[str] = frozenset(),
    automatic_adapter_keys: Set[str] = frozenset(),
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
    control_validators: Mapping[str, Callable[[str | None, str], str]] | None = None,
    controls_without_lookup: Set[str] = frozenset(),
    refresh_adapters: Callable[[], Awaitable[None]] | None = None,
    job_handlers: Mapping[str, JobHandler] | None = None,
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
        except (PublicationConflict, PublicationDeferred, DraftConflict) as error:
            raise HTTPException(409, str(error)) from None

    @router.get(
        "/content/feed",
        tags=["content"],
        summary="Посмотреть ленту публикаций",
        responses=PAGE_RESPONSES,
    )
    async def post_feed(
        request: Request,
        bearer: BearerCredentials,
        report_total: RequestedTotal,
        platform_id: UUID | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        search: Annotated[str | None, Query(max_length=120)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 30,
        offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    ) -> PostFeed:
        if from_date is not None and to_date is not None and from_date > to_date:
            raise HTTPException(422, "Начальная дата позже конечной.")
        async with editor(request, bearer, Action.VIEW_REPORTS) as (session, principal):
            return await read_post_feed(
                session,
                principal,
                platform_id=platform_id,
                from_date=from_date,
                to_date=to_date,
                search=search.strip() if search else None,
                limit=limit,
                offset=offset,
                report_total=report_total,
            )

    @router.get(
        "/content/expired",
        tags=["content"],
        summary="Посмотреть скисшие посты",
        responses=PAGE_RESPONSES,
    )
    async def expired_posts(
        request: Request,
        bearer: BearerCredentials,
        report_total: RequestedTotal,
        limit: Annotated[int, Query(ge=1, le=100)] = 30,
        offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    ) -> list[ExpiredPost]:
        async with editor(request, bearer, Action.VIEW_REPORTS) as (session, principal):
            return await list_expired_posts(
                session, principal, limit=limit, offset=offset, report_total=report_total
            )

    @router.post(
        "/content/{draft_id:uuid}/requeue",
        tags=["content"],
        status_code=204,
        summary="Вернуть скисший пост в очередь",
    )
    async def requeue_post(
        draft_id: UUID,
        data: RequeuePostInput,
        request: Request,
        bearer: BearerCredentials,
    ) -> None:
        async with editor(request, bearer, Action.APPROVE_PUBLICATION, mutation=True) as (
            session,
            principal,
        ):
            await requeue_expired_post(
                session,
                principal,
                draft_id,
                data.approval_id,
                automatic_adapter_keys=automatic_adapter_keys,
                automatic_adapters=automatic_adapters,
            )

    @router.get(
        "/content/media-plan/platforms",
        tags=["content"],
        summary="Площадки с адаптером для просмотра медиаплана",
    )
    async def available_plan_platforms(
        request: Request, bearer: BearerCredentials
    ) -> list[PlanPlatform]:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS) as (session, principal):
            return await plan_platforms(session, principal, automatic_adapter_keys)

    @router.get(
        "/content/media-plan", tags=["content"], summary="Медиаплан выбранной площадки на 14 дней"
    )
    async def media_plan(
        request: Request,
        bearer: BearerCredentials,
        platform_id: Annotated[
            UUID, Query(description="Площадка из GET /api/v1/content/media-plan/platforms.")
        ],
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
                    platform_id=platform_id,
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

    @router.get("/channels/adapters", tags=["channels"], summary="Адаптеры, статистика и доступ")
    async def adapters(request: Request, bearer: BearerCredentials) -> list[PlatformAdapterView]:
        async with editor(request, bearer, Action.MANAGE_DESTINATIONS) as (_, principal):
            return list_platform_adapters(principal)

    @router.get(
        "/channels/adapter-requests",
        tags=["channels"],
        summary="Посмотреть заявки на разработку адаптеров",
        description=(
            "В список входят активные площадки с адресами без совместимого адаптера. "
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

    @router.delete(
        "/channels/{platform_id:uuid}",
        tags=["channels"],
        status_code=204,
        summary="Удалить площадку из реестра",
        description=(
            "Приложение отменяет запланированные отправки и сохраняет историю публикаций. "
            "Если версия изменилась или отправка ещё не "
            "завершена, сервер возвращает HTTP 409."
        ),
    )
    async def remove_channel(
        request: Request,
        bearer: BearerCredentials,
        platform_id: UUID,
        version: Annotated[
            int, Query(ge=1, description="Версия площадки из GET /api/v1/channels.")
        ],
    ) -> Response:
        async with editor(request, bearer, Action.MANAGE_DESTINATIONS, mutation=True) as (
            session,
            principal,
        ):
            await delete_platform(session, principal, platform_id, version)
        if refresh_adapters is not None:
            await refresh_adapters()
        return Response(status_code=204)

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

    @router.get(
        "/channels/control-routes/{route_id:uuid}/panel",
        tags=["channels"],
        summary="Показать контрольный маршрут и последнее решение",
    )
    async def control_route_panel(
        request: Request, bearer: BearerCredentials, route_id: UUID
    ) -> ControlRoutePanelView:
        async with editor(request, bearer, Action.APPROVE_PUBLICATION) as (session, principal):
            route = await read_control_route(session, principal, route_id)
            current = await read_route_control_approval(session, principal, route_id)
            approval = (
                None
                if current is None
                else ControlDeliveryView(
                    **current.model_dump(),
                    job_state=await control_delivery_state(session, current.id),
                )
            )
            return ControlRoutePanelView(
                route=route,
                approval=approval,
                adapter_available=route.adapter_key in control_adapter_keys,
                editor_confirms=route.adapter_key in controls_without_lookup,
            )

    @router.post(
        "/channels/control-routes/{route_id:uuid}/approvals",
        tags=["channels"],
        summary="Согласовать отдельную контрольную публикацию",
        description="Без scheduled_at приложение начинает отправку сразу после согласования.",
        openapi_extra=json_request_body(ControlApprovalInput),
    )
    async def approve_route_control(
        request: Request, bearer: BearerCredentials, route_id: UUID, tasks: BackgroundTasks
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
            job_id = await enqueue_control_delivery(
                session, approved.id, scheduled_at=approved.scheduled_at
            )
        handler = (job_handlers or {}).get(CONTROL_DELIVERY_KIND)
        if data.scheduled_at is None and handler is not None:
            tasks.add_task(dispatch_control_now, sessions, job_id, approved.id, handler)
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

    @router.post(
        "/channels/control-routes/{route_id:uuid}/approvals/{approval_id:uuid}/confirm",
        tags=["channels"],
        summary="Подтвердить публикацию контрольного поста",
        description=(
            "Сверьте заголовок, текст и аккаунт с контрольным согласованием. "
            "Подтвердите, что пост появился."
        ),
        responses={
            403: {"description": "У пользователя нет права согласовать публикацию"},
            404: {"description": "Маршрут или согласование отсутствует"},
            409: {"description": "Для этого маршрута или попытки подтверждение недоступно"},
        },
    )
    async def confirm_route_control(
        request: Request, bearer: BearerCredentials, route_id: UUID, approval_id: UUID
    ) -> ControlApprovalView:
        async with editor(request, bearer, Action.APPROVE_PUBLICATION, mutation=True) as (
            session,
            principal,
        ):
            return await confirm_control_publication(
                session,
                principal,
                route_id,
                approval_id,
                adapter_keys=control_adapter_keys,
                without_lookup=controls_without_lookup,
            )

    @router.post(
        "/channels/control-routes/{route_id:uuid}/approvals/{approval_id:uuid}/new-test",
        tags=["channels"],
        summary="Подготовить новую проверку после неудачной контрольной отправки",
    )
    async def new_control_test(
        request: Request, bearer: BearerCredentials, route_id: UUID, approval_id: UUID
    ) -> ControlRouteView:
        async with editor(request, bearer, Action.APPROVE_PUBLICATION, mutation=True) as (
            session,
            principal,
        ):
            return await start_new_control_test(session, principal, route_id, approval_id)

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
        summary="Выбрать площадки для внешнего или собственного поста",
        description=(
            "Для новости разработки выберите отдельные каналы через /channels/{destination_id}. "
            "Для внешнего или собственного поста "
            "в `platform_names` укажите названия площадок с каналами на выбранных языках. "
            "В `expected_version` передайте `selection_version` из предпросмотра. "
            "Чтобы сохранить языки вместе с площадками, передайте в `release_languages` "
            "версию черновика `version` и список языков `languages`. "
            "Для собственного поста также доступно прежнее поле `own_languages`. "
            "Укажите только одно из этих полей. "
            "В automatic_routes можно выбрать точные назначения и маршруты "
            "из available_automatic_routes. Назначение ждёт выпуска до готовности маршрута."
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

    @router.put(
        "/approvals/{draft_id:uuid}/channels/{destination_id:uuid}",
        tags=["approvals"],
        summary="Включить или исключить канал для новости разработки",
        status_code=204,
    )
    async def development_channel(
        draft_id: UUID,
        destination_id: UUID,
        data: ChannelSelectionInput,
        request: Request,
        bearer: BearerCredentials,
    ) -> Response:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            await set_development_channel(
                session, principal, draft_id, destination_id, included=data.included
            )
        return Response(status_code=204)

    @router.post(
        "/approvals/{draft_id:uuid}/variants/{destination_id:uuid}",
        tags=["approvals"],
        summary="Проверить или согласовать текст для площадки",
    )
    async def variant(
        draft_id: UUID,
        destination_id: UUID,
        data: DestinationTextInput,
        request: Request,
        bearer: BearerCredentials,
    ) -> DestinationText:
        async with editor(request, bearer, Action.APPROVE_PUBLICATION, mutation=True) as (
            session,
            principal,
        ):
            return await approve_destination_text(
                session,
                principal,
                draft_id,
                destination_id,
                fingerprint=data.fingerprint,
                title=data.title,
                text=data.text,
                preview_only=data.preview_only,
            )

    @router.post(
        "/approvals/{draft_id:uuid}",
        tags=["approvals"],
        summary="Опубликовать согласованный пост сразу или поставить в очередь",
        description=(
            "Передайте `preview_token` из предпросмотра. "
            "Пост ждёт выбора площадок и готовых маршрутов. "
            "Обе команды запускают подготовку выбранных переводов собственного поста. "
            "При плановом выпуске указанная дата определяет время отправки."
        ),
        openapi_extra=json_request_body(ApproveInput),
    )
    async def confirm(
        request: Request, bearer: BearerCredentials, draft_id: UUID, tasks: BackgroundTasks
    ) -> ApprovalView | OwnReleaseView:
        async with editor(request, bearer, Action.APPROVE_PUBLICATION, mutation=True) as (
            session,
            principal,
        ):
            data = await read_json_request(
                request, ApproveInput, invalid_detail="Укажите токен предпросмотра"
            )
            approved = await approve(
                session,
                principal,
                draft_id,
                expected_preview_token=data.expected_preview_token,
                scheduled_at=data.scheduled_at,
                publish_now=data.publish_now,
                include_fact_citations=data.include_fact_citations,
                automatic_adapter_keys=automatic_adapter_keys,
                automatic_adapters=automatic_adapters,
            )
        handler = (job_handlers or {}).get(AUTOMATIC_DELIVERY_KIND)
        if isinstance(approved, ApprovalView) and data.publish_now and handler is not None:
            tasks.add_task(
                dispatch_publication_now,
                sessions,
                approved.id,
                handler=handler,
                adapter_keys=automatic_adapter_keys,
            )
        return approved

    @router.post(
        "/approvals/{draft_id:uuid}/urgent",
        tags=["approvals"],
        summary="Выделить место для срочного внешнего поста",
    )
    async def urgent_external(
        request: Request,
        draft_id: UUID,
        bearer: BearerCredentials,
        data: UrgentExternalInput,
        tasks: BackgroundTasks,
    ) -> ExternalPlanView:
        async with editor(request, bearer, Action.APPROVE_PUBLICATION, mutation=True) as (
            session,
            principal,
        ):
            preview = await get_preview(
                session,
                principal,
                draft_id,
                lock_for_release=True,
                automatic_adapter_keys=automatic_adapter_keys,
                automatic_adapters=automatic_adapters,
            )
            if preview.preview_token != data.expected_preview_token:
                raise PublicationConflict("Карточка выпуска изменилась. Откройте её повторно.")
            draft = await get_draft_for_change(
                session, principal, draft_id, Action.APPROVE_PUBLICATION
            )
            plan = await reserve_urgent_external(
                session, draft, adapter_keys=automatic_adapter_keys
            )
            view = ExternalPlanView.model_validate(plan)
            if preview.approval is not None and preview.approval.current:
                handler = (job_handlers or {}).get(AUTOMATIC_DELIVERY_KIND)
                if handler is not None:
                    tasks.add_task(
                        dispatch_publication_now,
                        sessions,
                        preview.approval.id,
                        handler=handler,
                        adapter_keys=automatic_adapter_keys,
                    )
            return view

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
    async def change_pause(
        request: Request,
        bearer: BearerCredentials,
        expected_paused: Annotated[
            bool | None, Query(description="Режим выпуска в открытой карточке")
        ] = None,
    ) -> DeliveryPause:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            data = await read_json_request(
                request, DeliveryPause, invalid_detail="Укажите paused со значением true или false"
            )
            return await set_pause(session, principal, data, expected_paused=expected_paused)

    @router.get(
        "/distribution/development-quota",
        tags=["distribution"],
        summary="Лимит новостей разработки",
    )
    async def get_development_quota(
        request: Request, bearer: BearerCredentials
    ) -> DevelopmentQuotaView:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS) as (session, principal):
            return await development_quota(session, principal)

    @router.put(
        "/distribution/development-quota",
        tags=["distribution"],
        summary="Изменить лимит новостей разработки",
        openapi_extra=json_request_body(DevelopmentQuotaInput),
    )
    async def update_development_quota(
        request: Request, bearer: BearerCredentials
    ) -> DevelopmentQuotaView:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            data = await read_json_request(
                request, DevelopmentQuotaInput, invalid_detail="Укажите целое число от нуля"
            )
            return await development_quota(session, principal, data)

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
        request: Request,
        bearer: BearerCredentials,
        expected_daily_limit: Annotated[int | None, Query(ge=0, le=2_147_483_647)] = None,
        expected_timezone: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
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
            expected = None
            if expected_daily_limit is not None and expected_timezone is not None:
                expected = (expected_daily_limit, expected_timezone)
            elif expected_daily_limit is not None or expected_timezone is not None:
                raise HTTPException(422, "Укажите лимит и часовой пояс из открытой карточки")
            return await set_external_quota(session, principal, data, expected=expected)

    @router.get(
        "/distribution/schedules",
        tags=["distribution"],
        summary="Показать расписания всех площадок",
        responses=PAGE_RESPONSES,
    )
    async def schedules(
        request: Request,
        bearer: BearerCredentials,
        report_total: RequestedTotal,
        kind: MaterialKind | None = None,
        search: Annotated[str | None, Query(max_length=120)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 30,
        offset: Annotated[int, Query(ge=0, le=2147483647)] = 0,
    ) -> list[ScheduleSummary]:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS) as (session, principal):
            return await schedule_list(
                session,
                principal,
                kind=kind,
                search=search,
                limit=limit,
                offset=offset,
                report_total=report_total,
            )

    @router.post(
        "/distribution/{draft_id:uuid}/automatic/{intent_id:uuid}/retry",
        tags=["distribution"],
        status_code=204,
        summary="Повторить одну отклонённую отправку",
        openapi_extra=json_request_body(ConfirmAutomaticInput),
    )
    async def retry_delivery(
        request: Request, bearer: BearerCredentials, draft_id: UUID, intent_id: UUID
    ) -> Response:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            data = await read_json_request(
                request, ConfirmAutomaticInput, invalid_detail="Проверьте номер попытки"
            )
            await retry_one_delivery(
                session,
                principal,
                draft_id,
                intent_id,
                attempt_id=data.attempt_id,
                send_number=data.send_number,
            )
        return Response(status_code=204)

    @router.get(
        _SCHEDULE_PATH,
        tags=["distribution"],
        summary="Посмотреть расписание, срок актуальности и результаты отправок",
    )
    async def scheduled(
        request: Request, bearer: BearerCredentials, draft_id: UUID
    ) -> ScheduleView:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS) as (session, principal):
            return await read_schedule(
                session,
                principal,
                draft_id,
                automatic_adapter_keys=automatic_adapter_keys,
                automatic_adapters=automatic_adapters,
            )

    @router.post(
        "/distribution/platforms/{platform_id:uuid}/retry-rejected",
        tags=["distribution"],
        summary="Повторить отклонённые отправки на выбранную площадку",
        description="Возвращает число языковых версий, для которых ускорен повтор отправки.",
    )
    async def retry_rejected(request: Request, bearer: BearerCredentials, platform_id: UUID) -> int:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            return await retry_rejected_deliveries(session, principal, platform_id)

    @router.get(
        "/distribution/{draft_id:uuid}/automatic",
        tags=["distribution"],
        summary="Посмотреть автоматические отправки и результаты по аккаунтам",
    )
    async def automatic_deliveries(
        request: Request, bearer: BearerCredentials, draft_id: UUID
    ) -> list[AutomaticDeliveryPanelEntry]:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS) as (session, principal):
            entries = await list_automatic_deliveries(session, principal, draft_id)
            adapters = await automatic_attempt_adapters(session, entries)
            retryable = await retryable_intents(session, draft_id)
            result = []
            for entry in entries:
                key = adapters.get(entry.attempt_id) if entry.attempt_id is not None else None
                available = key is not None and key in automatic_adapter_keys
                adapter = (automatic_adapters or {}).get(key) if key is not None else None
                confirm = (
                    available
                    and entry.attempt_state in {"accepted", "unknown"}
                    and editor_confirms_delivery(adapter)
                )
                result.append(
                    AutomaticDeliveryPanelEntry(
                        **entry.model_dump(),
                        rejection_message=REJECTION_MESSAGES.get(entry.rejection)
                        if entry.rejection
                        else None,
                        can_confirm=confirm,
                        can_retry=entry.intent_id in retryable,
                        can_reconcile=available and entry.awaits_reconciliation and not confirm,
                        can_verify_link=(
                            available
                            and not confirm
                            and entry.accepts_publication_link
                            and isinstance(adapter, PublicationURLVerifier)
                        ),
                    )
                )
            return result

    @router.post(
        "/distribution/{draft_id:uuid}/automatic/{intent_id:uuid}/confirm",
        tags=["distribution"],
        summary="Подтвердить появление поста в канале после автоматической отправки",
        openapi_extra=json_request_body(ConfirmAutomaticInput),
    )
    async def confirm_automatic(
        request: Request, bearer: BearerCredentials, draft_id: UUID, intent_id: UUID
    ) -> AutomaticDeliveryEntry:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            data = await read_json_request(
                request, ConfirmAutomaticInput, invalid_detail="Укажите попытку и номер отправки"
            )
            return await confirm_automatic_delivery(
                session,
                principal,
                draft_id,
                intent_id,
                attempt_id=data.attempt_id,
                send_number=data.send_number,
                adapters=automatic_adapters or {},
            )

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

    @router.post(
        "/distribution/{draft_id:uuid}/cancel-pending",
        tags=["distribution"],
        status_code=204,
        summary="Отменить указанные отправки до начала выпуска",
        openapi_extra=json_request_body(CancelDestinationsInput),
    )
    async def cancel_pending(
        request: Request, bearer: BearerCredentials, draft_id: UUID
    ) -> Response:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            data = await read_json_request(
                request, CancelDestinationsInput, invalid_detail="Укажите согласование и каналы"
            )
            # При конфликте в любом канале общая транзакция откатит все отмены.
            for destination_id in sorted(data.destination_ids):
                await cancel_scheduled_automatic_destination(
                    session,
                    principal,
                    draft_id,
                    destination_id,
                    expected_approval_id=data.approval_id,
                )
        return Response(status_code=204)

    @router.delete(
        "/distribution/{draft_id:uuid}/destinations/{destination_id:uuid}/automatic",
        tags=["distribution"],
        status_code=204,
        summary="Отменить ещё не начатую автоматическую отправку",
    )
    async def cancel_automatic(
        request: Request,
        bearer: BearerCredentials,
        draft_id: UUID,
        destination_id: UUID,
        expected_approval_id: Annotated[
            UUID | None, Query(description="Согласование в открытой карточке отправки")
        ] = None,
    ) -> Response:
        async with editor(request, bearer, Action.MANAGE_PUBLICATIONS, mutation=True) as (
            session,
            principal,
        ):
            await cancel_scheduled_automatic_destination(
                session,
                principal,
                draft_id,
                destination_id,
                expected_approval_id=expected_approval_id,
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
            return await set_schedule(
                session,
                principal,
                draft_id,
                data,
                automatic_adapter_keys=automatic_adapter_keys,
                automatic_adapters=automatic_adapters,
            )

    return router
