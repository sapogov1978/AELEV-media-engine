from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import JsonValue, SecretStr, ValidationError

from aelev_media_engine.editorial.language_settings import read_language_settings
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.editorial_bot.dialog_views import ButtonRows, language_name, language_page
from aelev_media_engine.editorial_bot.ingress import CONTROL_NOW
from aelev_media_engine.editorial_bot.input_state import current_input
from aelev_media_engine.editorial_bot.photo_transport import (
    EditorialBotTransportError,
    _exchange,
    _json_result,
    _require_private_chat,
)
from aelev_media_engine.job_models import JobState
from aelev_media_engine.publication.control_route_schemas import (
    MAX_CONTROL_TEXT,
    ControlApprovalInput,
    ControlApprovalView,
    ControlRouteView,
)
from aelev_media_engine.publication.control_routes import (
    approve_control_route,
    confirm_control_publication,
    read_control_route,
    read_route_control_approval,
    revoke_control_approval,
    start_new_control_test,
)
from aelev_media_engine.publication.control_worker import (
    control_delivery_state,
    enqueue_control_delivery,
    enqueue_control_reconciliation,
)
from aelev_media_engine.publication.models import Platform
from aelev_media_engine.publication.registry import (
    InvalidPlatformAccount,
    PlatformAccountUnavailable,
    PlatformNotFound,
    create_platform,
    delete_platform,
    list_adapter_requests,
    list_platform_adapters,
    list_platforms,
    platform_views,
    update_platform,
)
from aelev_media_engine.publication.schemas import (
    AccountCredentials,
    DestinationInput,
    DestinationView,
    PlatformAdapterView,
    PlatformInput,
    PlatformUpdate,
    PlatformView,
)
from aelev_media_engine.security.access import Action, authorize

if TYPE_CHECKING:
    from aelev_media_engine.editorial_bot.commands import _Dialog
    from aelev_media_engine.editorial_bot.dialog_keys import DialogAction
    from aelev_media_engine.editorial_bot.ingress import TelegramAnswer
    from aelev_media_engine.editorial_bot.models import EditorialBotInput

_PAGE_SIZE = 5
_COMMON = 999999
_CONTROL_PAGE_SIZE = 2800
_ROUTE_STATES = {
    "reserved": "готовится к отправке",
    "accepted": "площадка приняла пост",
    "unknown": (
        "результат неизвестен. Откройте аккаунт и проверьте, появился ли пост. "
        "Повторная отправка может создать дубль"
    ),
    "published": "пост опубликован",
    "absent": "площадка не подтвердила публикацию",
}


def _pager(dialog: _Dialog, operation: str, page: int, total: int) -> list[dict[str, JsonValue]]:
    buttons = []
    if page:
        buttons.append(dialog.button("Назад", operation, position=page - 1))
    if (page + 1) * _PAGE_SIZE < total:
        buttons.append(dialog.button("Далее", operation, position=page + 1))
    return buttons


def _valid_page(page: int, total: int) -> bool:
    return page >= 0 and (page == 0 or page * _PAGE_SIZE < total)


async def open_section(dialog: _Dialog, name: str, page: int = 0) -> TelegramAnswer:
    authorize(dialog.principal, Action.MANAGE_DESTINATIONS)
    if name == "adapter_requests":
        return await _requests(dialog, page)
    records = await list_platforms(dialog.session, dialog.principal)
    if not _valid_page(page, len(records)):
        return dialog.stale()
    start = page * _PAGE_SIZE
    rows = [
        [dialog.button(platform.name, "mpcard", platform.id)]
        for platform in records[start : start + _PAGE_SIZE]
    ]
    if pager := _pager(dialog, "mplist", page, len(records)):
        rows.append(pager)
    rows.append([dialog.button("Добавить площадку", "mpnew")])
    rows.append([dialog.button("Заявки на адаптеры", "mprequests")])
    return dialog.message(
        "Площадки и адаптеры" if records else "Площадки и адаптеры\n\nПока нет площадок.", *rows
    )


async def _requests(dialog: _Dialog, page: int) -> TelegramAnswer:
    requests = await list_adapter_requests(dialog.session, dialog.principal)
    if not _valid_page(page, len(requests)):
        return dialog.stale()
    start = page * _PAGE_SIZE
    rows = [
        [dialog.button(item.name, "mprequest", item.platform_id)]
        for item in requests[start : start + _PAGE_SIZE]
    ]
    if pager := _pager(dialog, "mprequests", page, len(requests)):
        rows.append(pager)
    rows.append([dialog.button("К площадкам", "mplist")])
    text = "Заявки на адаптеры" if requests else "Заявок на адаптеры нет."
    catalog = _adapter_choices(dialog)
    text += "\n\nГотовые адаптеры\n" + (
        "\n".join(item.display_name for item in catalog[:30]) or "Пока нет адаптеров."
    )
    return dialog.message(text, *rows)


async def _request_card(dialog: _Dialog, target: UUID) -> TelegramAnswer:
    requests = await list_adapter_requests(dialog.session, dialog.principal)
    request = next((item for item in requests if item.platform_id == target), None)
    if request is None:
        return await _requests(dialog, 0)
    rows: list[list[dict[str, JsonValue]]] = []
    for destination in request.destinations:
        rows.append([{"text": language_name(destination.language), "url": destination.url}])
    return dialog.message(
        f"{request.name}\n\nПлощадка ждёт адаптер.",
        *rows,
        [dialog.button("Открыть площадку", "mpcard", target)],
        [dialog.button("К заявкам", "mprequests")],
    )


async def _read_platform(dialog: _Dialog, target: UUID) -> PlatformView:
    platform = await dialog.session.get(Platform, target, populate_existing=True)
    if platform is None or platform.deleted_at is not None:
        raise PlatformNotFound("Площадка не найдена")
    return (await platform_views(dialog.session, [platform]))[0]


def _languages(platform: PlatformView) -> tuple[Language, ...]:
    return tuple(item.language for item in platform.destinations)


def _version(platform: PlatformView) -> str:
    return f"{platform.version}:" + ",".join(_languages(platform))


def _destination(platform: PlatformView, language: Language) -> DestinationView:
    return next(item for item in platform.destinations if item.language == language)


def _destinations(
    platform: PlatformView, replacement: DestinationInput | None = None
) -> tuple[DestinationInput, ...]:
    return tuple(
        replacement
        if replacement is not None and replacement.language == item.language
        else DestinationInput(language=item.language, url=item.url, enabled=item.enabled)
        for item in platform.destinations
    )


async def _update(dialog: _Dialog, platform: PlatformView, **changes: object) -> PlatformView:
    data = PlatformUpdate.model_validate(
        {
            "name": platform.name,
            "enabled": platform.enabled,
            "expected_version": platform.version,
            "destinations": _destinations(platform),
            **changes,
        }
    )
    updated = await update_platform(dialog.session, dialog.principal, platform.id, data)
    return (await platform_views(dialog.session, [updated]))[0]


def _card(
    dialog: _Dialog, platform: PlatformView, notice: str | None = None, *, page: int = 0
) -> TelegramAnswer:
    state = "Площадка включена" if platform.enabled else "Площадка выключена"
    adapter = f"Адаптер — {platform.adapter}" if platform.adapter else "Адаптер ещё не выбран."
    label = "Выключить площадку" if platform.enabled else "Включить площадку"
    rows = [
        [
            dialog.button(label, "mptoggle", platform.id, version=_version(platform)),
            dialog.button("Переименовать", "mprename", platform.id, version=_version(platform)),
        ],
        [dialog.button("Выбрать адаптер", "mpadapters", platform.id)],
    ]
    choices: ButtonRows = []
    for index, language in enumerate(_languages(platform)):
        target = _destination(platform, language)
        available = "включён" if target.enabled else "выключен" if target.url else "без адреса"
        choices.append(
            [
                dialog.button(
                    f"{language_name(language)} · {available}",
                    "mpdest",
                    platform.id,
                    index,
                    version=_version(platform),
                )
            ]
        )
    rows.extend(
        language_page(
            choices,
            page,
            lambda label, position: dialog.button(label, "mpcard", platform.id, position),
        )
    )
    if platform.adapter:
        rows.append(
            [
                dialog.button("Режим доступа", "mpmode", platform.id),
                dialog.button("Сбор статистики", "mpstats", platform.id),
            ]
        )
        if platform.credential_mode == "shared":
            rows.append([_access_button(dialog, platform, _COMMON, "Задать общий доступ")])
    rows.append(
        [dialog.button("Удалить площадку", "mpdelete", platform.id, version=_version(platform))]
    )
    rows.append([dialog.button("К площадкам", "mplist")])
    text = "\n".join((platform.name, state, adapter))
    return dialog.message(f"{notice}\n\n{text}" if notice else text, *rows)


def _destination_card(
    dialog: _Dialog, platform: PlatformView, index: int, notice: str | None = None
) -> TelegramAnswer:
    language = _languages(platform)[index]
    item = _destination(platform, language)
    state = "Назначение включено" if item.enabled else "Назначение выключено"
    access = "Доступ настроен" if item.credentials_configured else "Доступ не задан"
    rows = [
        [
            dialog.button(
                "Изменить адрес" if item.url else "Задать адрес",
                "mpurl",
                platform.id,
                index,
                version=_version(platform),
            )
        ]
    ]
    if item.url:
        rows.insert(0, [{"text": "Открыть аккаунт", "url": item.url}])
        rows.append(
            [
                dialog.button(
                    "Выключить" if item.enabled else "Включить",
                    "mpdesttoggle",
                    platform.id,
                    index,
                    version=_version(platform),
                ),
                dialog.button(
                    "Убрать адрес", "mpclear", platform.id, index, version=_version(platform)
                ),
            ]
        )
        if platform.adapter and platform.credential_mode == "separate":
            rows.append(
                [
                    _access_button(
                        dialog,
                        platform,
                        index,
                        "Заменить доступ" if item.credentials_configured else "Задать доступ",
                    )
                ]
            )
    if item.control_route_id is not None:
        rows.append([dialog.button("Проверить маршрут", "mproute", item.control_route_id)])
    rows.append([dialog.button("К площадке", "mpcard", platform.id)])
    text = f"{platform.name} · {language_name(language)}\n{state}\n{access}"
    return dialog.message(f"{notice}\n\n{text}" if notice else text, *rows)


def _access_button(
    dialog: _Dialog, platform: PlatformView, index: int, fallback: str
) -> dict[str, JsonValue]:
    adapter = _access_fields(dialog, platform)
    scope = (
        "shared"
        if index == _COMMON
        else str(_destination(platform, _languages(platform)[index]).id)
    )
    if adapter and adapter.device_link:
        fallback = "Подключить устройство"
        if rows := dialog.form_rows(fallback, f"platforms?platform={platform.id}&access={scope}"):
            return rows[0][0]
    if adapter and adapter.browser_authorization:
        label = f"Подключить через {adapter.display_name}"
        if dialog.public_origin:
            page = f"{dialog.public_origin}/manage/settings/platforms"
            return {"text": label, "url": f"{page}#platform-{platform.id}/access-{scope}"}
        fallback = label
    return dialog.button(fallback, "mpaccess", platform.id, index, version=_version(platform))


def _adapter_choices(dialog: _Dialog) -> list[PlatformAdapterView]:
    return list_platform_adapters(dialog.principal)


def _adapter_version(platform: PlatformView, adapters: list[PlatformAdapterView]) -> str:
    return f"{platform.version}:" + ",".join(item.key for item in adapters)


def _adapter_card(dialog: _Dialog, platform: PlatformView, page: int) -> TelegramAnswer:
    adapters = _adapter_choices(dialog)
    options = [None, *(item.key for item in adapters)]
    if not _valid_page(page, len(options)):
        return dialog.stale()
    start = page * _PAGE_SIZE
    version = _adapter_version(platform, adapters)
    rows = []
    for index, key in enumerate(options[start : start + _PAGE_SIZE], start=start):
        label = key or "Автоматически"
        mark = "✓ " if key == platform.adapter else ""
        rows.append(
            [dialog.button(f"{mark}{label}", "mpsetadapter", platform.id, index, version=version)]
        )
    pager = []
    if page:
        pager.append(dialog.button("Назад", "mpadapters", platform.id, page - 1))
    if (page + 1) * _PAGE_SIZE < len(options):
        pager.append(dialog.button("Далее", "mpadapters", platform.id, page + 1))
    if pager:
        rows.append(pager)
    rows.append([dialog.button("К площадке", "mpcard", platform.id)])
    return dialog.message(f"{platform.name}\n\nВыберите адаптер.", *rows)


def _access_fields(dialog: _Dialog, platform: PlatformView) -> PlatformAdapterView | None:
    return next((item for item in _adapter_choices(dialog) if item.key == platform.adapter), None)


_ANALYTICS_ACCESS = {
    "public": "Публичные данные. Отдельный доступ не нужен.",
    "publication": "Использует доступ к публикации.",
    "separate": "Нужен отдельный доступ для статистики.",
    "unavailable": "Адаптер пока не собирает эти данные.",
}


def _analytics_card(dialog: _Dialog, platform: PlatformView) -> TelegramAnswer:
    adapter = _access_fields(dialog, platform)
    lines = [f"{platform.name}\n\nСбор статистики"]
    if adapter and adapter.analytics:
        for item in adapter.analytics:
            lines.append(
                " ".join(
                    filter(
                        None,
                        (
                            f"{item.label}.",
                            _ANALYTICS_ACCESS[item.access],
                            item.details,
                        ),
                    )
                )
            )
    else:
        lines.append("В адаптере нет описания статистики.")
    return dialog.message("\n".join(lines), [dialog.button("К площадке", "mpcard", platform.id)])


_ACCESS_MODES = ("shared", "separate")
_ACCESS_LABELS = ("Один доступ для всех языков", "Отдельный доступ для каждого языка")


def _access_mode_card(dialog: _Dialog, platform: PlatformView) -> TelegramAnswer:
    rows = [
        [
            dialog.button(
                ("✓ " if mode == platform.credential_mode else "") + label,
                "mpsetmode",
                platform.id,
                index,
                version=_version(platform),
            )
        ]
        for index, (mode, label) in enumerate(zip(_ACCESS_MODES, _ACCESS_LABELS, strict=True))
    ]
    return dialog.message(
        f"{platform.name}\n\nВыберите режим доступа. После смены режима настройте доступ заново.",
        *rows,
        [dialog.button("К площадке", "mpcard", platform.id)],
    )


async def _ask_access(dialog: _Dialog, platform: PlatformView, index: int) -> TelegramAnswer:
    fields = _access_fields(dialog, platform)
    if fields is None or (not fields.fields and fields.device_link is None):
        return _card(dialog, platform, "Сначала подключите подходящий адаптер.")
    if (index == _COMMON) != (platform.credential_mode == "shared"):
        return _card(dialog, platform, "Откройте текущий режим доступа.")
    if index != _COMMON and _destination(platform, _languages(platform)[index]).url is None:
        return _destination_card(dialog, platform, index, "Сначала задайте адрес аккаунта.")
    if fields.device_link:
        access = _access_button(dialog, platform, index, "Подключить устройство")
        if "web_app" in access:
            return dialog.message(
                platform.name, [access], [dialog.button("К площадке", "mpcard", platform.id)]
            )
        return _card(dialog, platform, "Задайте публичный адрес редакции и настройте бота.")
    if fields.browser_authorization:
        if not dialog.public_origin:
            return dialog.message(
                "Задайте публичный адрес редакции в настройках.",
                [dialog.button("К площадке", "mpcard", platform.id)],
            )
        return dialog.message(
            platform.name,
            [_access_button(dialog, platform, index, "Подключить аккаунт")],
            [dialog.button("К площадке", "mpcard", platform.id)],
        )
    if rows := dialog.form_rows("Ввести данные доступа", f"platforms?platform={platform.id}"):
        return dialog.message(
            platform.name, *rows, [dialog.button("К площадке", "mpcard", platform.id)]
        )
    await dialog.begin(
        "mp_access", platform=str(platform.id), version=_version(platform), index=index
    )
    description = (
        "Отправьте значение одним сообщением."
        if len(fields.fields) == 1
        else "Отправьте значения одним сообщением. Каждое значение начинайте с новой строки."
    )
    labels = []
    for field in fields.fields:
        if field.purpose == "analytics":
            labels.append(f"{field.label} (для статистики)")
        else:
            optional = (
                " (необязательно, можно оставить строку пустой)" if not field.required else ""
            )
            labels.append(field.label + optional)
    if any(field.purpose == "analytics" for field in fields.fields):
        description += "\nЕсли статистика не нужна, оставьте её поля пустыми."
    text = description + "\n\n" + "\n".join(labels)
    for field in fields.fields:
        if field.description:
            text += f"\n\n{field.label}. {field.description}"
    return dialog.message(text, [dialog.button("Отмена", "mpcard", platform.id)])


async def _remove_credential_message(dialog: _Dialog) -> bool:
    if dialog.bot_token is None:
        return True
    message_id = dialog.incoming_message_id
    if message_id is None:
        return False
    _require_private_chat(dialog.chat_id)
    try:
        response = await _exchange(
            dialog.bot_token,
            method="POST",
            path="/deleteMessage",
            content=json.dumps({"chat_id": dialog.chat_id, "message_id": message_id}).encode(),
        )
    except EditorialBotTransportError:
        return False
    try:
        return _json_result(response) is True
    except EditorialBotTransportError:
        return False


async def _save_access(
    dialog: _Dialog, platform: PlatformView, state: EditorialBotInput, text: str
) -> TelegramAnswer:
    fields = _access_fields(dialog, platform)
    if fields and fields.device_link:
        await dialog.clear()
        return _card(dialog, platform, "Используйте кнопку «Подключить устройство».")
    if fields and fields.browser_authorization:
        await dialog.clear()
        return _card(dialog, platform, "Для подключения используйте кнопку авторизации площадки.")
    values = text.splitlines()
    if fields is None or not 1 <= len(values) <= len(fields.fields):
        return dialog.message("Проверьте число полей доступа и повторите ввод.")
    credentials: AccountCredentials = {}
    for number, field in enumerate(fields.fields):
        value = values[number].strip() if number < len(values) else ""
        if field.required and field.purpose == "publication" and not value:
            return dialog.message("Заполните все обязательные поля доступа.")
        if value:
            credentials[field.name] = SecretStr(value)
    index = state.data["index"]
    assert type(index) is int and (index == _COMMON or 0 <= index < len(_languages(platform)))
    try:
        async with dialog.session.begin_nested():
            if index == _COMMON:
                changed = await _update(dialog, platform, credentials=credentials)
            else:
                current = _destination(platform, _languages(platform)[index])
                replacement = DestinationInput(
                    language=current.language,
                    url=current.url,
                    enabled=current.enabled,
                    credentials=credentials,
                )
                changed = await _update(
                    dialog, platform, destinations=_destinations(platform, replacement)
                )
    except (InvalidPlatformAccount, PlatformAccountUnavailable, ValidationError):
        return dialog.message(
            "Не удалось настроить доступ. Проверьте данные и повторите ввод.",
            [dialog.button("Отмена", "mpcard", platform.id)],
        )
    await dialog.clear()
    if index == _COMMON:
        return _card(dialog, changed, "Доступ настроен для включённых назначений.")
    return _destination_card(dialog, changed, index, "Доступ настроен.")


async def _control_view(
    dialog: _Dialog, route_id: UUID, notice: str | None = None, *, page: int = 0
) -> TelegramAnswer:
    route = await read_control_route(dialog.session, dialog.principal, route_id)
    approval = await read_route_control_approval(dialog.session, dialog.principal, route.id)
    rows: list[list[dict[str, JsonValue]]] = [
        [{"text": "Открыть аккаунт", "url": route.destination_url}],
    ]
    lines = [f"Контрольный пост · {language_name(route.language)}"]
    if notice:
        lines.append(notice)
    if not route.current:
        lines.append("Площадка изменилась. Откройте её актуальный маршрут.")
    elif route.qualified_at:
        lines.append("Маршрут прошёл проверку.")
    elif approval is None:
        lines.append("Для проверки согласуйте отдельный контрольный пост.")
        rows.append(
            [
                dialog.button(
                    "Подготовить контрольный пост", "mpcontrol", route_id, version=route.route_token
                )
            ]
        )
    if approval is not None:
        state = await control_delivery_state(dialog.session, approval.id)
        zone = await dialog.zone()
        lines.extend(_control_status(approval, state, zone, dialog.now))
        content = approval.text
        pages = max(1, (len(content) + _CONTROL_PAGE_SIZE - 1) // _CONTROL_PAGE_SIZE)
        if not 0 <= page < pages:
            return dialog.stale()
        position = _CONTROL_PAGE_SIZE * page
        lines.append(content[position : position + _CONTROL_PAGE_SIZE])
        if pages > 1:
            commands = []
            if page:
                commands.append(dialog.button("Назад", "mproute", route_id, page - 1))
            if page + 1 < pages:
                commands.append(dialog.button("Далее", "mproute", route_id, page + 1))
            rows.append(commands)
        if route.current and approval.revoked_at is None and approval.attempt_state is None:
            rows.append(
                [
                    dialog.button(
                        "Отозвать согласование", "mprevoke", route_id, version=route.route_token
                    )
                ]
            )
        if route.current and approval.revoked_at is None:
            if approval.can_start_new_test:
                rows.append(
                    [
                        dialog.button(
                            "Подготовить новый контрольный пост",
                            "mpnewtest",
                            route_id,
                            version=route.route_token,
                        )
                    ]
                )
            if (
                page + 1 == pages
                and approval.attempt_state == "accepted"
                and route.adapter_key in dialog.controls_without_lookup
            ):
                rows.append(
                    [
                        dialog.button(
                            "Подтвердить, что пост виден",
                            "mpconfirm",
                            route_id,
                            version=route.route_token,
                        )
                    ]
                )
            elif (
                approval.attempt_state in {"accepted", "unknown", "reserved"}
                and route.adapter_key not in dialog.controls_without_lookup
                and state not in {JobState.QUEUED, JobState.RUNNING}
            ):
                rows.append(
                    [
                        dialog.button(
                            "Сверить результат", "mpreconcile", route_id, version=route.route_token
                        )
                    ]
                )
    rows.append(
        [dialog.button("Обновить", "mproute", route_id), dialog.button("К площадкам", "mplist")]
    )
    return dialog.message("\n\n".join(lines), *rows)


def _control_status(
    approval: ControlApprovalView, job: JobState | None, zone: ZoneInfo, now: datetime
) -> list[str]:
    if approval.revoked_at is not None:
        return ["Согласование отозвано."]
    if approval.rejection_message:
        return [approval.rejection_message]
    if approval.attempt_state is not None:
        status = _ROUTE_STATES[approval.attempt_state]
    elif job is JobState.DEAD_LETTER:
        status = "отправка завершилась ошибкой. Обратитесь к администратору"
    elif approval.scheduled_at > now:
        status = "отправка запланирована. Действий от вас не требуется"
    else:
        status = "запрос принят. Нажмите «Обновить», чтобы узнать результат"
    return [
        f"Состояние — {status}.",
        f"Согласованное время — {approval.scheduled_at.astimezone(zone):%d.%m.%Y %H:%M}.",
        *([approval.title] if approval.title else []),
    ]


async def _control_action(dialog: _Dialog, action: DialogAction, supplied: str) -> TelegramAnswer:
    assert action.target is not None
    route = await read_control_route(dialog.session, dialog.principal, action.target)
    authorize(dialog.principal, Action.APPROVE_PUBLICATION)
    if not route.current or not dialog.verifies(action, supplied, route.route_token):
        return dialog.stale()
    if action.operation == "mpcontrol":
        if not await _available_control(dialog, route):
            return await _control_view(dialog, route.id, "Адаптер пока недоступен.")
        flow = await dialog.begin("mp_ctitle", route=str(route.id), route_token=route.route_token)
        return dialog.message(
            "Введите заголовок контрольного поста.",
            [dialog.button("Без заголовка", "mpnotitle", flow, version=str(flow))],
            [dialog.button("Отмена", "mproute", route.id)],
        )
    approval = await read_route_control_approval(dialog.session, dialog.principal, route.id)
    if approval is None:
        return await _control_view(dialog, route.id)
    if action.operation == "mpnewtest":
        new_route = await start_new_control_test(
            dialog.session, dialog.principal, route.id, approval.id
        )
        return await _control_view(dialog, new_route.id)
    if action.operation == "mprevoke":
        await revoke_control_approval(dialog.session, dialog.principal, route.id, approval.id)
        return await _control_view(dialog, route.id, "Согласование отозвано.")
    if not await _available_control(dialog, route):
        return await _control_view(dialog, route.id, "Адаптер пока недоступен.")
    if action.operation == "mpconfirm":
        await confirm_control_publication(
            dialog.session,
            dialog.principal,
            route.id,
            approval.id,
            adapter_keys=dialog.control_adapter_keys,
            without_lookup=dialog.controls_without_lookup,
        )
        return await _control_view(dialog, route.id, "Редактор подтвердил публикацию.")
    await enqueue_control_reconciliation(
        dialog.session,
        approval.id,
        adapter_keys=dialog.control_adapter_keys,
        without_lookup=dialog.controls_without_lookup,
    )
    return await _control_view(dialog, route.id, "Сверка поставлена в очередь.")


async def _available_control(dialog: _Dialog, route: ControlRouteView) -> bool:
    if route.adapter_key not in dialog.control_adapter_keys and dialog.refresh_adapters is not None:
        await dialog.refresh_adapters()
    return route.adapter_key in dialog.control_adapter_keys


async def _control_title(
    dialog: _Dialog, state: EditorialBotInput, title: str | None
) -> TelegramAnswer:
    if title is not None and len(title) > 300:
        return dialog.message("Сократите заголовок до 300 символов.")
    await dialog.begin("mp_ctext", **{**state.data, "title": title})
    return dialog.message(
        "Отправьте текст контрольного поста.",
        [dialog.button("Отмена", "mproute", UUID(str(state.data["route"])))],
    )


async def _control_time(
    dialog: _Dialog, state: EditorialBotInput, time: datetime | None
) -> TelegramAnswer:
    flow = await dialog.begin(
        "mp_cconfirm", **{**state.data, "scheduled": time.isoformat() if time else None}
    )
    return await _control_preview(dialog, state, time, flow)


async def _control_preview(
    dialog: _Dialog, state: EditorialBotInput, time: datetime | None, flow: UUID, *, page: int = 0
) -> TelegramAnswer:
    route = await read_control_route(
        dialog.session, dialog.principal, UUID(str(state.data["route"]))
    )
    if not route.current or route.route_token != state.data["route_token"]:
        return dialog.stale()
    title = state.data.get("title")
    zone = await dialog.zone()
    content = str(state.data["text"])
    pages = (len(content) + _CONTROL_PAGE_SIZE - 1) // _CONTROL_PAGE_SIZE
    if not 0 <= page < pages:
        return dialog.stale()
    start = page * _CONTROL_PAGE_SIZE
    rows: list[list[dict[str, JsonValue]]] = [
        [{"text": "Проверить адрес аккаунта", "url": route.destination_url}],
    ]
    pager = []
    if page:
        pager.append(dialog.button("Назад", "mpcpage", flow, page - 1, version=str(flow)))
    if page + 1 < pages:
        pager.append(dialog.button("Далее", "mpcpage", flow, page + 1, version=str(flow)))
    if pager:
        rows.append(pager)
    if page + 1 == pages:
        rows.append(
            [dialog.button("Согласовать контрольный пост", "mpsendtest", flow, version=str(flow))]
        )
    rows.append([dialog.button("Отмена", "mproute", route.id)])
    progress = f" · {page + 1} из {pages}" if pages > 1 else ""
    when = (
        f"Выпуск {time.astimezone(zone):%d.%m.%Y в %H:%M} ({zone.key})"
        if time
        else "Отправка сразу после согласования."
    )
    text = (
        f"Контрольный пост · {language_name(route.language)}{progress}\n{when}\n\n"
        + (f"{title}\n\n" if title else "")
        + content[start : start + _CONTROL_PAGE_SIZE]
    )
    return dialog.message(text, *rows)


async def _commit_control(dialog: _Dialog, state: EditorialBotInput) -> TelegramAnswer:
    route = await read_control_route(
        dialog.session, dialog.principal, UUID(str(state.data["route"]))
    )
    if not await _available_control(dialog, route):
        return await _control_view(dialog, route.id, "Адаптер пока недоступен.")
    data = ControlApprovalInput.model_validate(
        {
            "expected_route_token": state.data["route_token"],
            "title": state.data.get("title"),
            "text": state.data["text"],
            "scheduled_at": state.data["scheduled"],
        }
    )
    if validate := dialog.control_validators.get(route.adapter_key):
        try:
            validate(data.title, data.text)
        except ValueError:
            return dialog.message("Адаптер не принимает такой текст. Подготовьте пост заново.")
    approval = await approve_control_route(dialog.session, dialog.principal, route.id, data)
    job_id = await enqueue_control_delivery(
        dialog.session, approval.id, scheduled_at=approval.scheduled_at
    )
    message = "Контрольный пост поставлен в очередь."
    if data.scheduled_at is None:
        dialog.session.info[CONTROL_NOW] = (job_id, approval.id)
        message = "Запрос на немедленную отправку принят."
    await dialog.clear()
    return await _control_view(dialog, route.id, message)


async def _flow_callback(dialog: _Dialog, action: DialogAction, supplied: str) -> TelegramAnswer:
    state = await current_input(dialog.session, dialog.principal.actor_id, now=dialog.now)
    if (
        state is None
        or action.target != state.id
        or not dialog.verifies(action, supplied, str(state.id))
    ):
        return dialog.stale()
    if action.operation == "mpcreate" and state.action == "mp_confirm":
        data = PlatformInput.model_validate(
            {
                "name": state.data["name"],
                "destinations": [
                    DestinationInput(language=language, enabled=False)
                    for language in (await read_language_settings(dialog.session)).languages
                ],
            }
        )
        platform = await create_platform(dialog.session, dialog.principal, data)
        await dialog.clear()
        view = (await platform_views(dialog.session, [platform]))[0]
        return _card(dialog, view, "Площадка добавлена.")
    if action.operation == "mpnotitle" and state.action == "mp_ctitle":
        return await _control_title(dialog, state, None)
    if action.operation == "mpnow" and state.action == "mp_cdate":
        return await _control_time(dialog, state, None)
    if action.operation == "mpmore" and state.action == "mp_cdate":
        await dialog.begin("mp_ctext", **state.data)
        return dialog.message("Отправьте продолжение контрольного поста.")
    if action.operation == "mpcpage" and state.action == "mp_cconfirm":
        return await _control_preview(
            dialog,
            state,
            datetime.fromisoformat(str(state.data["scheduled"]))
            if state.data["scheduled"]
            else None,
            state.id,
            page=action.position,
        )
    if action.operation == "mpsendtest" and state.action == "mp_cconfirm":
        return await _commit_control(dialog, state)
    return dialog.stale()


async def callback(dialog: _Dialog, action: DialogAction, supplied: str) -> TelegramAnswer:
    authorize(dialog.principal, Action.MANAGE_DESTINATIONS)
    operation = action.operation
    if operation in {"mpcreate", "mpnotitle", "mpnow", "mpmore", "mpcpage", "mpsendtest"}:
        return await _flow_callback(dialog, action, supplied)
    if (
        operation in {"mpcontrol", "mprevoke", "mpconfirm", "mpreconcile", "mpnewtest"}
        and action.target is not None
    ):
        return await _control_action(dialog, action, supplied)
    if operation in {"mplist", "mprequests", "mpnew", "mprequest", "mproute"}:
        if not dialog.verifies(action, supplied):
            return dialog.stale()
        await dialog.clear()
        if operation in {"mplist", "mprequests"}:
            section = "platforms" if operation == "mplist" else "adapter_requests"
            return await open_section(dialog, section, action.position)
        if operation == "mpnew":
            await dialog.begin("mp_name")
            return dialog.message("Введите название площадки.", [dialog.button("Отмена", "mplist")])
        if action.target is None:
            return dialog.stale()
        if operation == "mprequest":
            return await _request_card(dialog, action.target)
        return await _control_view(dialog, action.target, page=action.position)

    if action.target is None:
        return dialog.stale()
    try:
        platform = await _read_platform(dialog, action.target)
    except PlatformNotFound:
        return await open_section(dialog, "platforms")
    if operation == "mpsetadapter":
        options = _adapter_choices(dialog)
        if not dialog.verifies(action, supplied, _adapter_version(platform, options)):
            return dialog.stale()
        if action.position > len(options):
            return dialog.stale()
        adapter = options[action.position - 1].key if action.position else None
        await dialog.clear()
        return _card(
            dialog, await _update(dialog, platform, adapter=adapter), "Настройки сохранены."
        )
    navigation = operation in {"mpcard", "mpadapters", "mpmode", "mpstats"}
    if not dialog.verifies(action, supplied, "navigation" if navigation else _version(platform)):
        return dialog.stale()
    await dialog.clear()
    if operation == "mpcard":
        return _card(dialog, platform, page=action.position)
    if operation == "mpadapters":
        return _adapter_card(dialog, platform, action.position)
    if operation == "mpmode":
        return _access_mode_card(dialog, platform)
    if operation == "mpstats":
        return _analytics_card(dialog, platform)
    if operation == "mpsetmode" and 0 <= action.position < len(_ACCESS_MODES):
        changed = await _update(dialog, platform, credential_mode=_ACCESS_MODES[action.position])
        return _card(dialog, changed, "Режим доступа сохранён.")
    if operation == "mpdelete":
        return dialog.message(
            f"Удалить площадку «{platform.name}» из редакции? "
            "Приложение отменит запланированные отправки на эту площадку на всех языках. "
            "Каналы и опубликованные посты сохранятся.",
            [
                dialog.button(
                    "Подтвердить удаление", "mpremove", platform.id, version=_version(platform)
                )
            ],
            [dialog.button("Отмена", "mpcard", platform.id)],
        )
    if operation == "mpremove":
        await delete_platform(dialog.session, dialog.principal, platform.id, platform.version)
        return await open_section(dialog, "platforms")
    if operation == "mptoggle":
        return _card(dialog, await _update(dialog, platform, enabled=not platform.enabled))
    if operation == "mprename":
        await dialog.begin("mp_rename", platform=str(platform.id), version=_version(platform))
        return dialog.message(
            "Введите новое название площадки.", [dialog.button("Отмена", "mpcard", platform.id)]
        )
    if operation == "mpaccess" and (
        action.position == _COMMON or action.position < len(_languages(platform))
    ):
        return await _ask_access(dialog, platform, action.position)
    if not 0 <= action.position < len(_languages(platform)):
        return dialog.stale()
    return await _destination_action(dialog, action, platform)


async def _destination_action(
    dialog: _Dialog, action: DialogAction, platform: PlatformView
) -> TelegramAnswer:
    index = action.position
    operation = action.operation
    item = _destination(platform, _languages(platform)[index])
    if operation == "mpdest":
        return _destination_card(dialog, platform, index)
    if operation == "mpurl":
        await dialog.begin(
            "mp_url", platform=str(platform.id), version=_version(platform), index=index
        )
        adapter = _access_fields(dialog, platform)
        field = adapter.destination_field if adapter else None
        if field:
            prompt = f"{field.label} · {language_name(item.language)}\n\n{field.description}"
            prompt += "\n\nОтправьте ссылку целиком."
        else:
            prompt = f"Отправьте HTTPS-адрес аккаунта. Язык — {language_name(item.language)}."
        return dialog.message(
            prompt,
            [dialog.button("Отмена", "mpdest", platform.id, index, version=_version(platform))],
        )
    if operation == "mpclear":
        return dialog.message(
            f"Убрать адрес назначения?\n\n{platform.name} · {language_name(item.language)}",
            [
                dialog.button(
                    "Убрать адрес", "mpclearok", platform.id, index, version=_version(platform)
                )
            ],
            [dialog.button("Отмена", "mpdest", platform.id, index, version=_version(platform))],
        )
    if operation in {"mpclearok", "mpdesttoggle"}:
        if item.url is None:
            return _destination_card(dialog, platform, index, "Сначала задайте адрес аккаунта.")
        replacement = DestinationInput(
            language=item.language,
            url=None if operation == "mpclearok" else item.url,
            enabled=operation == "mpdesttoggle" and not item.enabled,
        )
        platform = await _update(
            dialog, platform, destinations=_destinations(platform, replacement)
        )
        return _destination_card(dialog, platform, index)
    return dialog.stale()


async def receive(dialog: _Dialog, state: EditorialBotInput, text: str | None) -> TelegramAnswer:
    authorize(dialog.principal, Action.MANAGE_DESTINATIONS)
    if state.action == "mp_access" and not await _remove_credential_message(dialog):
        return dialog.message(
            "Telegram не удалил сообщение. Удалите его в чате и повторите ввод.",
            [dialog.button("Отмена", "mplist")],
        )
    if text is None or not text.strip():
        return dialog.message("Отправьте текст или выберите действие в меню.")
    text = text.strip()
    if state.action == "mp_name":
        if len(text) > 300:
            return dialog.message("Сократите название до 300 символов.")
        flow = await dialog.begin("mp_confirm", name=text)
        return dialog.message(
            f"Добавить площадку «{text}»?",
            [dialog.button("Добавить", "mpcreate", flow, version=str(flow))],
            [dialog.button("Отмена", "mplist")],
        )
    if state.action in {"mp_ctitle", "mp_ctext", "mp_cdate"}:
        return await _receive_control(dialog, state, text)
    if state.action not in {"mp_url", "mp_rename", "mp_access"}:
        return dialog.stale()
    platform = await _read_platform(dialog, UUID(str(state.data["platform"])))
    if _version(platform) != state.data["version"]:
        await dialog.clear()
        return _card(dialog, platform, "Площадка изменилась. Проверьте её настройки.")
    if state.action == "mp_access":
        return await _save_access(dialog, platform, state, text)
    if state.action == "mp_rename":
        if len(text) > 300:
            return dialog.message("Сократите название до 300 символов.")
        changed = await _update(dialog, platform, name=text)
        await dialog.clear()
        return _card(dialog, changed, "Название сохранено.")
    index = state.data["index"]
    assert type(index) is int and 0 <= index < len(_languages(platform))
    item = _destination(platform, _languages(platform)[index])
    try:
        new = DestinationInput(language=item.language, url=text, enabled=item.enabled)
        changed = await _update(dialog, platform, destinations=_destinations(platform, new))
    except ValidationError:
        return dialog.message("Укажите допустимый HTTPS-адрес, который не занят другим языком.")
    await dialog.clear()
    return _destination_card(dialog, changed, index, "Адрес сохранён.")


async def _receive_control(dialog: _Dialog, state: EditorialBotInput, text: str) -> TelegramAnswer:
    authorize(dialog.principal, Action.APPROVE_PUBLICATION)
    if state.action == "mp_ctitle":
        return await _control_title(dialog, state, text)
    if state.action == "mp_ctext":
        existing = state.data.get("text")
        updated = f"{existing}\n\n{text}" if isinstance(existing, str) else text
        if len(updated) > MAX_CONTROL_TEXT:
            return dialog.message(f"Сократите текст до {MAX_CONTROL_TEXT} символов.")
        zone = await dialog.zone()
        flow = await dialog.begin("mp_cdate", **{**state.data, "text": updated})
        return dialog.message(
            f"Введите дату и время в формате ДД.ММ.ГГГГ ЧЧ:ММ. Часовой пояс — {zone.key}.",
            [dialog.button("Отправить сейчас", "mpnow", flow, version=str(flow))],
            [dialog.button("Добавить продолжение", "mpmore", flow, version=str(flow))],
            [dialog.button("Отмена", "mproute", UUID(str(state.data["route"])))],
        )
    try:
        date = datetime.strptime(text, "%d.%m.%Y %H:%M")
    except ValueError:
        return dialog.message("Введите дату и время в формате ДД.ММ.ГГГГ ЧЧ:ММ.")
    zone = await dialog.zone()
    first = date.replace(tzinfo=zone, fold=0)
    second = date.replace(tzinfo=zone, fold=1)
    if first.utcoffset() != second.utcoffset():
        return dialog.message("Выберите другое время. В этот час меняется часовой пояс.")
    planned = first.astimezone(UTC)
    if planned <= dialog.now:
        return dialog.message("Это время прошло. Введите дату и время в будущем.")
    return await _control_time(dialog, state, planned)
