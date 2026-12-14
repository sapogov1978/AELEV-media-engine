from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError

from aelev_media_engine.editorial_bot.dialog_views import language_name, plan
from aelev_media_engine.publication.api import ReconcileAutomaticInput
from aelev_media_engine.publication.automatic_operator import (
    AutomaticDeliveryEntry,
    automatic_attempt_adapters,
    cancel_scheduled_automatic_destination,
    confirm_automatic_delivery,
    list_automatic_deliveries,
    reconcile_automatic_delivery,
    retry_rejected_deliveries,
)
from aelev_media_engine.publication.automatic_transport import (
    PublicationURLVerifier,
    editor_confirms_delivery,
)
from aelev_media_engine.publication.control_transport import REJECTION_MESSAGES
from aelev_media_engine.publication.delivery import get_pause, set_pause
from aelev_media_engine.publication.external_quota import (
    development_quota,
    read_external_quota,
    set_external_quota,
)
from aelev_media_engine.publication.schedule import ScheduleNotFound, read_schedule
from aelev_media_engine.publication.schemas import (
    DeliveryPause,
    DevelopmentQuotaInput,
    ExternalQuotaInput,
    ExternalQuotaView,
)
from aelev_media_engine.security.access import Action, authorize

if TYPE_CHECKING:
    from aelev_media_engine.editorial_bot.commands import _Dialog
    from aelev_media_engine.editorial_bot.dialog_keys import DialogAction
    from aelev_media_engine.editorial_bot.ingress import TelegramAnswer
    from aelev_media_engine.editorial_bot.models import EditorialBotInput


_PAGE_SIZE = 5
_ZONES = (
    ("Белград", "Europe/Belgrade"),
    ("Москва", "Europe/Moscow"),
    ("Лондон", "Europe/London"),
    ("Нью-Йорк", "America/New_York"),
    ("UTC", "UTC"),
)
_DELIVERY_STATES = {
    "reserved": "отправка началась",
    "accepted": "площадка приняла пост",
    "unknown": "результат неизвестен",
    "published": "опубликовано",
    "absent": "площадка не подтвердила публикацию",
}


@dataclass(frozen=True, slots=True)
class _Destination:
    approval_id: UUID
    destination_id: UUID
    label: str
    url: str
    current: bool
    entry: AutomaticDeliveryEntry | None

    @property
    def state(self) -> str:
        if self.entry is None:
            return "отправка не началась"
        if self.entry.cancelled_at is not None:
            return "отменена"
        if self.entry.rejection:
            return REJECTION_MESSAGES[self.entry.rejection]
        if self.entry.attempt_state is not None:
            return _DELIVERY_STATES[self.entry.attempt_state]
        return "ждёт отправки"

    @property
    def can_cancel(self) -> bool:
        return self.current and (
            self.entry is None
            or (self.entry.attempt_id is None and self.entry.cancelled_at is None)
        )

    @property
    def can_reconcile(self) -> bool:
        return self.entry is not None and self.entry.awaits_reconciliation

    @property
    def snapshot(self) -> str:
        observed = self.entry.model_dump(mode="json") if self.entry is not None else None
        return json.dumps(
            (str(self.approval_id), str(self.destination_id), self.url, observed),
            sort_keys=True,
        )


def _quota_version(quota: ExternalQuotaView) -> str:
    return f"{quota.daily_limit}:{quota.timezone}"


async def open_section(dialog: _Dialog, name: str, page: int = 0) -> TelegramAnswer:
    return await plan(
        dialog.session, dialog.principal, page=page, button=dialog.button, **dialog.adapters
    )


async def _settings(dialog: _Dialog, *, notice: str | None = None) -> TelegramAnswer:
    authorize(dialog.principal, Action.MANAGE_PUBLICATIONS)
    pause = await get_pause(dialog.session, dialog.principal)
    quota = await read_external_quota(dialog.session, dialog.principal)
    development = await development_quota(dialog.session, dialog.principal)
    status = "Выпуск на паузе." if pause.paused else "Выпуск включён."
    text = (
        f"Общие настройки выпуска\n\n{status}\n"
        f"Новостей разработки в сутки на площадку · {development.daily_limit}\n"
        f"Внешние публикации сегодня · {quota.used} из {quota.daily_limit}\n"
        f"Часовой пояс редакции · {quota.timezone}"
    )
    if notice:
        text += f"\n\n{notice}"
    return dialog.message(
        text,
        [dialog.button("Медиаплан", "plan")],
        [
            dialog.button(
                "Возобновить выпуск" if pause.paused else "Приостановить выпуск",
                "mdpause",
                position=int(not pause.paused),
                version=str(pause.paused),
            )
        ],
        [
            dialog.button(
                "Лимит новостей разработки", "mddevlimit", version=str(development.daily_limit)
            )
        ],
        [dialog.button("Лимит внешних постов", "mdlimit", version=_quota_version(quota))],
        [dialog.button("Изменить часовой пояс", "mdzone", version=_quota_version(quota))],
    )


async def _destinations(dialog: _Dialog, draft_id: UUID) -> list[_Destination]:
    entries = await list_automatic_deliveries(dialog.session, dialog.principal, draft_id)
    try:
        schedule = await read_schedule(
            dialog.session, dialog.principal, draft_id, **dialog.adapters
        )
    except ScheduleNotFound:
        return []
    previous = {(item.approval_id, item.destination_id): item for item in entries}
    destinations = []
    for target in schedule.automatic_targets:
        key = schedule.approval_id, target.destination_id
        destinations.append(
            _Destination(
                schedule.approval_id,
                target.destination_id,
                f"{target.platform_name} · {language_name(target.language)}",
                target.url,
                schedule.approval_current,
                previous.pop(key, None),
            )
        )
    destinations.extend(
        _Destination(
            entry.approval_id,
            entry.destination_id,
            "Прежняя отправка",
            entry.destination_url,
            False,
            entry,
        )
        for entry in previous.values()
    )
    return destinations


async def _delivery_list(dialog: _Dialog, draft_id: UUID, page: int) -> TelegramAnswer:
    records = await _destinations(dialog, draft_id)
    offset = page * _PAGE_SIZE
    rows = [
        [
            dialog.button(
                f"{item.label[:40]} · {item.state}",
                "mdtarget",
                draft_id,
                index,
                version=item.snapshot,
            )
        ]
        for index, item in enumerate(records[offset : offset + _PAGE_SIZE], start=offset)
    ]
    pages = []
    if page > 0:
        pages.append(dialog.button("Назад", "mddeliver", draft_id, page - 1))
    if len(records) > offset + _PAGE_SIZE:
        pages.append(dialog.button("Далее", "mddeliver", draft_id, page + 1))
    if pages:
        rows.append(pages)
    return dialog.message(
        "Отправки поста" if records else "У поста пока нет назначений для отправки.",
        *rows,
        draft=draft_id,
    )


def _evidence_adapters(dialog: _Dialog) -> frozenset[str]:
    return frozenset(
        key
        for key, adapter in dialog.adapters["automatic_adapters"].items()
        if key in dialog.adapters["automatic_adapter_keys"]
        and isinstance(adapter, PublicationURLVerifier)
    )


async def _show_destination(
    dialog: _Dialog,
    draft_id: UUID,
    position: int,
    item: _Destination,
    *,
    notice: str | None = None,
) -> TelegramAnswer:
    rows = []
    if item.can_cancel:
        rows.append(
            [
                dialog.button(
                    "Отменить отправку", "mdcancel", draft_id, position, version=item.snapshot
                )
            ]
        )
    if item.can_reconcile and item.entry is not None:
        adapters = await automatic_attempt_adapters(dialog.session, [item.entry])
        key = adapters.get(item.entry.attempt_id) if item.entry.attempt_id is not None else None
        if key is not None and key in dialog.adapters["automatic_adapter_keys"]:
            adapter = dialog.adapters["automatic_adapters"].get(key)
            confirm = item.entry.attempt_state in {
                "accepted",
                "unknown",
            } and editor_confirms_delivery(adapter)
            rows.append(
                [
                    dialog.button(
                        "Подтвердить публикацию" if confirm else "Сверить результат",
                        "mdcheck" if confirm else "mdrecon",
                        draft_id,
                        position,
                        version=item.snapshot,
                    )
                ]
            )
            if (
                not confirm
                and item.entry.accepts_publication_link
                and key in _evidence_adapters(dialog)
            ):
                rows.append(
                    [
                        dialog.button(
                            "Указать ссылку на пост",
                            "mdlink",
                            draft_id,
                            position,
                            version=item.snapshot,
                        )
                    ]
                )
    rows.append([dialog.button("К отправкам", "mddeliver", draft_id, position // _PAGE_SIZE)])
    text = f"{item.label}\n{item.url}\n\nСостояние · {item.state}"
    return dialog.message(f"{notice}\n\n{text}" if notice else text, *rows, draft=draft_id)


async def _queue_reconciliation(
    dialog: _Dialog, draft_id: UUID, item: _Destination, url: str | None = None
) -> _Destination:
    assert item.entry is not None
    entry = await reconcile_automatic_delivery(
        dialog.session,
        dialog.principal,
        draft_id,
        item.entry.intent_id,
        adapter_keys=frozenset(dialog.adapters["automatic_adapter_keys"]),
        publication_url=url,
        evidence_adapter_keys=_evidence_adapters(dialog),
    )
    return replace(item, entry=entry)


async def _delivery_action(
    dialog: _Dialog, action: DialogAction, supplied: str, draft_id: UUID
) -> TelegramAnswer:
    if action.operation == "mddeliver":
        if not dialog.verifies(action, supplied):
            return dialog.stale(draft_id)
        await dialog.clear()
        return await _delivery_list(dialog, draft_id, action.position)

    records = await _destinations(dialog, draft_id)
    if action.position >= len(records):
        return dialog.stale(draft_id)
    item = records[action.position]
    if not dialog.verifies(action, supplied, item.snapshot):
        return dialog.stale(draft_id)
    await dialog.clear()
    match action.operation:
        case "mdtarget":
            return await _show_destination(dialog, draft_id, action.position, item)
        case "mdcancel" if item.can_cancel:
            return dialog.message(
                f"Отменить отправку?\n\n{item.label}\n{item.url}",
                [
                    dialog.button(
                        "Да, отменить", "mdstop", draft_id, action.position, version=item.snapshot
                    ),
                    dialog.button(
                        "Назад", "mdtarget", draft_id, action.position, version=item.snapshot
                    ),
                ],
                draft=draft_id,
            )
        case "mdstop" if item.can_cancel:
            await cancel_scheduled_automatic_destination(
                dialog.session,
                dialog.principal,
                draft_id,
                item.destination_id,
                expected_approval_id=item.approval_id,
            )
            return await _delivery_list(dialog, draft_id, action.position // _PAGE_SIZE)
        case "mdcheck" if item.can_reconcile:
            return dialog.message(
                f"Откройте канал. Этот пост виден в канале?\n\n{item.label}\n{item.url}",
                [
                    dialog.button(
                        "Да, пост виден",
                        "mdvisible",
                        draft_id,
                        action.position,
                        version=item.snapshot,
                    ),
                    dialog.button(
                        "Назад", "mdtarget", draft_id, action.position, version=item.snapshot
                    ),
                ],
                draft=draft_id,
            )
        case "mdvisible" if item.can_reconcile and item.entry is not None:
            if item.entry.attempt_id is None or item.entry.send_number is None:
                return dialog.stale(draft_id)
            entry = await confirm_automatic_delivery(
                dialog.session,
                dialog.principal,
                draft_id,
                item.entry.intent_id,
                attempt_id=item.entry.attempt_id,
                send_number=item.entry.send_number,
                adapters=dialog.adapters["automatic_adapters"],
            )
            return await _show_destination(
                dialog,
                draft_id,
                action.position,
                replace(item, entry=entry),
                notice="Публикация подтверждена.",
            )
        case "mdrecon" if item.can_reconcile:
            item = await _queue_reconciliation(dialog, draft_id, item)
            return await _show_destination(
                dialog, draft_id, action.position, item, notice="Сверка поставлена в очередь."
            )
        case "mdlink" if item.can_reconcile:
            await dialog.begin(
                "md_link", draft=str(draft_id), position=action.position, snapshot=item.snapshot
            )
            return dialog.message(
                "Пришлите HTTPS-ссылку на пост в этом аккаунте.",
                [dialog.button("Отмена", "mddeliver", draft_id, action.position // _PAGE_SIZE)],
                draft=draft_id,
            )
    return dialog.stale(draft_id)


async def callback(dialog: _Dialog, action: DialogAction, supplied: str) -> TelegramAnswer:
    authorize(dialog.principal, Action.MANAGE_PUBLICATIONS)
    if action.operation == "mdretry" and action.target is not None:
        if not dialog.verifies(action, supplied):
            return dialog.stale()
        count = await retry_rejected_deliveries(dialog.session, dialog.principal, action.target)
        return dialog.message(
            f"Готовы к повторной отправке: {count}."
            if count
            else "Отправки уже ожидают обработки.",
            [dialog.button("Медиаплан", "plan", action.target)],
        )
    if action.target is not None:
        return await _delivery_action(dialog, action, supplied, action.target)
    name = action.operation
    if name == "mdmenu" and dialog.verifies(action, supplied):
        await dialog.clear()
        return await _settings(dialog)
    if name == "mdpause" and action.position in (0, 1):
        paused = await get_pause(dialog.session, dialog.principal)
        expected = paused.paused
        if (
            not dialog.verifies(action, supplied, str(expected))
            or bool(action.position) == expected
        ):
            return dialog.stale()
        await dialog.clear()
        await set_pause(
            dialog.session,
            dialog.principal,
            DeliveryPause(paused=bool(action.position)),
            expected_paused=expected,
        )
        return await _settings(dialog)

    if name == "mddevlimit":
        current = await development_quota(dialog.session, dialog.principal)
        if not dialog.verifies(action, supplied, str(current.daily_limit)):
            return dialog.stale()
        await dialog.begin("md_dev_limit", limit=current.daily_limit)
        return _quota_prompt(
            dialog,
            "Сколько новостей разработки может выйти за сутки на каждой площадке? Можно указать 0.",
        )

    quota = await read_external_quota(dialog.session, dialog.principal)
    if not dialog.verifies(action, supplied, _quota_version(quota)):
        return dialog.stale()
    expected_quota = (quota.daily_limit, quota.timezone)
    match name:
        case "mdlimit":
            await dialog.begin("md_limit", limit=quota.daily_limit, zone=quota.timezone)
            return _quota_prompt(
                dialog, "Введите число внешних публикаций в сутки. Можно указать 0."
            )
        case "mdzone":
            await dialog.clear()
            return dialog.message(
                "Выберите часовой пояс редакции.",
                *[
                    [
                        dialog.button(
                            label, "mdzonepick", position=index, version=_quota_version(quota)
                        )
                    ]
                    for index, (label, _) in enumerate(_ZONES)
                ],
                [dialog.button("Другой часовой пояс", "mdzoneedit", version=_quota_version(quota))],
                [dialog.button("Отмена", "mdmenu")],
            )
        case "mdzonepick" if action.position < len(_ZONES):
            await dialog.clear()
            data = ExternalQuotaInput(
                daily_limit=quota.daily_limit, timezone=_ZONES[action.position][1]
            )
            await set_external_quota(
                dialog.session, dialog.principal, data, expected=expected_quota
            )
            return await _settings(dialog, notice="Часовой пояс сохранён.")
        case "mdzoneedit":
            await dialog.begin("md_timezone", limit=quota.daily_limit, zone=quota.timezone)
            return _quota_prompt(dialog, "Введите часовой пояс. Например, Europe/Belgrade.")
    return dialog.stale()


def _quota_prompt(dialog: _Dialog, text: str) -> TelegramAnswer:
    return dialog.message(text, [dialog.button("Отмена", "mdmenu")])


async def receive(dialog: _Dialog, state: EditorialBotInput, text: str | None) -> TelegramAnswer:
    authorize(dialog.principal, Action.MANAGE_PUBLICATIONS)
    if state.action == "md_link":
        return await _receive_link(dialog, state, text)
    if state.action == "md_dev_limit":
        value = (text or "").strip()
        if not value.isascii() or not value.isdecimal() or len(value) > 10:
            return _quota_prompt(dialog, "Введите целое число от 0 до 2 147 483 647.")
        expected_limit = state.data.get("limit")
        if type(expected_limit) is not int:
            return dialog.stale()
        try:
            update = DevelopmentQuotaInput(daily_limit=int(value), expected_limit=expected_limit)
        except ValidationError:
            return _quota_prompt(dialog, "Введите целое число от 0 до 2 147 483 647.")
        await development_quota(dialog.session, dialog.principal, update)
        await dialog.clear()
        return await _settings(dialog, notice="Лимит новостей разработки сохранён.")
    limit, zone = state.data.get("limit"), state.data.get("zone")
    if type(limit) is not int or not isinstance(zone, str):
        return dialog.stale()
    expected = (limit, zone)
    value = (text or "").strip()
    if state.action == "md_limit":
        if not value.isascii() or not value.isdecimal() or len(value) > 10:
            return _quota_prompt(dialog, "Введите целое число от 0 до 2 147 483 647.")
        try:
            data = ExternalQuotaInput(daily_limit=int(value), timezone=zone)
        except ValidationError:
            return _quota_prompt(dialog, "Введите целое число от 0 до 2 147 483 647.")
        notice = "Суточный лимит сохранён."
    elif state.action == "md_timezone":
        try:
            data = ExternalQuotaInput(daily_limit=limit, timezone=ZoneInfo(value).key or value)
        except (ValueError, ZoneInfoNotFoundError):
            return _quota_prompt(dialog, "Укажите часовой пояс. Например, Europe/Belgrade.")
        notice = "Часовой пояс сохранён."
    else:
        return dialog.stale()
    await set_external_quota(dialog.session, dialog.principal, data, expected=expected)
    await dialog.clear()
    return await _settings(dialog, notice=notice)


async def _receive_link(
    dialog: _Dialog, state: EditorialBotInput, text: str | None
) -> TelegramAnswer:
    draft, position, snapshot = (state.data.get(key) for key in ("draft", "position", "snapshot"))
    if not isinstance(draft, str) or type(position) is not int or not isinstance(snapshot, str):
        return dialog.stale()
    draft_id = UUID(draft)
    records = await _destinations(dialog, draft_id)
    if position >= len(records) or records[position].snapshot != snapshot:
        return dialog.stale(draft_id)
    item = records[position]
    if not item.can_reconcile:
        return dialog.stale(draft_id)
    try:
        data = ReconcileAutomaticInput(publication_url=(text or "").strip())
    except ValidationError:
        return dialog.message(
            "Укажите HTTPS-ссылку на пост.",
            [dialog.button("Отмена", "mddeliver", draft_id, position // _PAGE_SIZE)],
            draft=draft_id,
        )
    item = await _queue_reconciliation(dialog, draft_id, item, data.publication_url)
    await dialog.clear()
    return await _show_destination(
        dialog, draft_id, position, item, notice="Ссылка поставлена на сверку."
    )
