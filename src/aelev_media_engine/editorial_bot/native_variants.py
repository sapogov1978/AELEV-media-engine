from __future__ import annotations

import json
from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import UUID

from aelev_media_engine.editorial_bot.dialog_views import language_name
from aelev_media_engine.editorial_bot.input_state import current_input
from aelev_media_engine.publication.variants import approve_destination_text
from aelev_media_engine.security.access import Action, authorize

if TYPE_CHECKING:
    from pydantic import JsonValue

    from aelev_media_engine.editorial_bot.commands import _Dialog
    from aelev_media_engine.editorial_bot.dialog_keys import DialogAction
    from aelev_media_engine.editorial_bot.ingress import TelegramAnswer
    from aelev_media_engine.editorial_bot.models import EditorialBotInput
    from aelev_media_engine.publication.schemas import DestinationText

_PAGE = 8
_STATUS = {
    "fits": "Полный текст помещается",
    "invalid": "Площадка не принимает этот вариант",
    "proposed": "Нужно согласовать сокращение",
    "over_limit": "Текст превышает лимит",
    "approved": "Сокращение согласовано",
}


def _version(item: DestinationText) -> str:
    values = [str(item.destination_id), item.fingerprint, item.state, item.title, item.text]
    return sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def _view(
    dialog: _Dialog, draft_id: UUID, item: DestinationText, flow: UUID, page: int = 0
) -> TelegramAnswer:
    actions = []
    if item.state in {"proposed", "over_limit"}:
        actions.extend(
            [
                dialog.button("Изменить текст", "mvbody", flow, version=str(flow)),
            ]
        )
        if item.title:
            actions.insert(
                0, dialog.button("Изменить заголовок", "mvtitle", flow, version=str(flow))
            )
    if item.state == "proposed":
        actions.append(dialog.button("Согласовать вариант", "mvaccept", flow, version=str(flow)))
    heading = (
        f"{item.platform_name} · {language_name(item.language)}\n"
        f"{_STATUS[item.state]}. Использовано {item.used} из {item.maximum}."
    )
    if item.reason:
        heading += f"\n{item.reason}"
    return dialog.pages(
        draft_id,
        heading,
        item.rendered,
        page=page,
        page_target=flow,
        page_length=1600,
        operation="mvpage",
        version=str(flow),
        actions=actions,
        tools=[[dialog.button("К площадкам", "mvlist", draft_id)]],
    )


async def _inspect(dialog: _Dialog, data: dict[str, JsonValue], *, save: bool) -> DestinationText:
    title = data.get("title")
    return await approve_destination_text(
        dialog.session,
        dialog.principal,
        UUID(str(data["draft"])),
        UUID(str(data["destination"])),
        fingerprint=str(data["fingerprint"]),
        title=title if isinstance(title, str) else None,
        text=str(data["text"]),
        preview_only=not save,
    )


async def callback(dialog: _Dialog, action: DialogAction, supplied: str) -> TelegramAnswer:
    authorize(dialog.principal, Action.APPROVE_PUBLICATION)
    if action.target is None:
        return dialog.stale()
    if action.operation in {"mvlist", "mvselect"}:
        draft_id = action.target
        preview = await dialog.preview(draft_id)
        variants = preview.destination_texts
        if not preview.variants_allowed:
            return dialog.message(
                "Сначала согласуйте исходный текст и дождитесь отбора материала.", draft=draft_id
            )
        if action.operation == "mvlist" and dialog.verifies(action, supplied):
            await dialog.clear()
            start = action.position * _PAGE
            rows = [
                [
                    dialog.button(
                        f"{item.platform_name} · {language_name(item.language)}",
                        "mvselect",
                        draft_id,
                        index,
                        version=_version(item),
                    )
                ]
                for index, item in enumerate(variants[start : start + _PAGE], start)
            ]
            nav = []
            if start:
                nav.append(dialog.button("Назад", "mvlist", draft_id, action.position - 1))
            if start + _PAGE < len(variants):
                nav.append(dialog.button("Далее", "mvlist", draft_id, action.position + 1))
            if nav:
                rows.append(nav)
            return dialog.message(
                "Выберите текст для просмотра." if rows else "Варианты пока не готовы.",
                *rows,
                [dialog.button("К выпуску", "release", draft_id)],
            )
        if action.operation != "mvselect" or action.position >= len(variants):
            return dialog.stale(draft_id)
        item = variants[action.position]
        if not dialog.verifies(action, supplied, _version(item)):
            return dialog.stale(draft_id)
        flow = await dialog.begin(
            "mv_view",
            draft=str(draft_id),
            destination=str(item.destination_id),
            fingerprint=item.fingerprint,
            title=item.title,
            text=item.text,
            version=_version(item),
        )
        return _view(dialog, draft_id, item, flow)

    state = await current_input(dialog.session, dialog.principal.actor_id, now=dialog.now)
    if (
        state is None
        or state.id != action.target
        or not dialog.verifies(action, supplied, str(state.id))
    ):
        return dialog.stale()
    draft_id = UUID(str(state.data["draft"]))
    preview = await dialog.preview(draft_id)
    current = next(
        (
            v
            for v in preview.destination_texts
            if str(v.destination_id) == state.data["destination"]
        ),
        None,
    )
    if current is None or _version(current) != state.data.get("version"):
        return dialog.stale(draft_id)
    item = current
    if state.action != "mv_view":
        return dialog.stale(draft_id)
    if action.operation == "mvpage":
        visible = (
            await _inspect(dialog, state.data, save=False) if state.data.get("edited") else item
        )
        return _view(dialog, draft_id, visible, state.id, action.position)
    if item.state not in {"proposed", "over_limit"}:
        return dialog.stale(draft_id)
    if action.operation == "mvaccept":
        await _inspect(dialog, state.data, save=True)
        await dialog.clear()
        return dialog.message(
            "Вариант для площадки согласован.", [dialog.button("К выпуску", "release", draft_id)]
        )
    if action.operation in {"mvtitle", "mvbody"}:
        title = action.operation == "mvtitle"
        await dialog.begin("mv_title" if title else "mv_body", **state.data)
        rows = [[dialog.button("К площадкам", "mvlist", draft_id)]]
        return dialog.message(
            "Пришлите заголовок для этой площадки."
            if title
            else "Пришлите текст для этой площадки.",
            *rows,
        )
    return dialog.stale(draft_id)


async def _edited(dialog: _Dialog, state: EditorialBotInput, text: str | None) -> TelegramAnswer:
    data = {**state.data, "title" if state.action == "mv_title" else "text": text, "edited": True}
    item = await _inspect(dialog, data, save=False)
    flow = await dialog.begin("mv_view", **data)
    return _view(dialog, UUID(str(data["draft"])), item, flow)


async def receive(dialog: _Dialog, state: EditorialBotInput, text: str | None) -> TelegramAnswer:
    authorize(dialog.principal, Action.APPROVE_PUBLICATION)
    if state.action not in {"mv_title", "mv_body"} or text is None:
        return dialog.message("Продолжите кнопками предпросмотра.")
    if state.action == "mv_title" and len(text) > 300:
        return dialog.message("Пришлите заголовок длиной до 300 символов.")
    return await _edited(dialog, state, text)
