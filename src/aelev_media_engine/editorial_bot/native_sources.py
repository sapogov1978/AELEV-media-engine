from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker

from aelev_media_engine.editorial.tags import (
    TagInput,
    create_tag,
    delete_tag,
    get_tag,
    list_tags,
    rename_tag,
)
from aelev_media_engine.editorial_bot.menu import SECTIONS
from aelev_media_engine.security.access import Action, authorize, permits
from aelev_media_engine.sources.api import (
    confirmed_source_at,
    discover_source,
    register_discovered_source,
    source_view,
    update_discovered_source,
)
from aelev_media_engine.sources.removal import archive_source, removal_preview
from aelev_media_engine.sources.schemas import (
    SourceAddress,
    SourceKind,
    SourceOperation,
    SourceUpdate,
)
from aelev_media_engine.sources.service import (
    get_registered_source,
    list_registered_sources,
    set_source_enabled,
    update_source,
)

if TYPE_CHECKING:
    from aelev_media_engine.editorial.models import EditorialTag
    from aelev_media_engine.editorial_bot.commands import _Dialog
    from aelev_media_engine.editorial_bot.dialog_keys import DialogAction
    from aelev_media_engine.editorial_bot.ingress import TelegramAnswer
    from aelev_media_engine.editorial_bot.models import EditorialBotInput
    from aelev_media_engine.sources.models import Source


@dataclass(frozen=True, slots=True)
class _Section:
    name: str
    listing: str
    number: int
    kind: SourceKind | None


_SECTIONS = (
    _Section("internal_sources", "msinternal", 0, SourceKind.DEVELOPMENT),
    _Section("external_sources", "msexternal", 1, SourceKind.EXTERNAL),
    _Section("tags", "mstags", 2, None),
)
_BY_NAME = {section.name: section for section in _SECTIONS}
_BY_LISTING = {section.listing: section for section in _SECTIONS}
_PAGE_SIZE = 5


def _section_at(value: object) -> _Section | None:
    if type(value) is int and 0 <= value < len(_SECTIONS):
        return _SECTIONS[value]
    return None


def _kind(section: _Section) -> SourceKind:
    assert section.kind is not None
    return section.kind


def _manage(section: _Section) -> Action:
    return Action.MANAGE_PUBLICATIONS if section.kind is None else Action.MANAGE_SOURCES


async def open_section(
    dialog: _Dialog, name: str, page: int = 0, *, notice: str | None = None
) -> TelegramAnswer:
    section = _BY_NAME[name]
    authorize(dialog.principal, SECTIONS[name].permission)
    offset = page * _PAGE_SIZE
    limit = _PAGE_SIZE + 1
    if section.kind is None:
        tags = await list_tags(dialog.session, offset=offset, limit=limit)
        entries = [(tag.id, tag.name) for tag in tags]
        add = "Добавить хештег"
        empty = "В реестре пока нет хештегов."
    else:
        sources = await list_registered_sources(
            dialog.session, section.kind, offset=offset, limit=limit
        )
        entries = []
        for source in sources:
            view = source_view(source)
            status = "Включён" if view.enabled else "Выключен"
            label = source.display_name
            if len(label) > 49:
                label = label[:48] + "…"
            entries.append((source.id, f"{label} · {status}"))
        add = "Добавить источник"
        empty = "В этом разделе пока нет источников."
    rows = [
        [dialog.button(label, "mscard", target, section.number)]
        for target, label in entries[:_PAGE_SIZE]
    ]
    if permits(dialog.principal, _manage(section)):
        rows.insert(0, [dialog.button(add, "msnew", position=section.number)])
    pages = []
    if page > 0:
        pages.append(dialog.button("Назад", section.listing, position=page - 1))
    if len(entries) > _PAGE_SIZE:
        pages.append(dialog.button("Далее", section.listing, position=page + 1))
    if pages:
        rows.append(pages)
    parts = [SECTIONS[name].title]
    if notice:
        parts.append(notice)
    if not entries:
        parts.append(empty)
    return dialog.message("\n\n".join(parts), *rows)


def _source_card(
    dialog: _Dialog, section: _Section, source: Source, *, notice: str | None = None
) -> TelegramAnswer:
    view = source_view(source)
    status = "Включён" if view.enabled else "Выключен"
    rows = [
        [
            dialog.button(
                "Выключить" if view.enabled else "Включить",
                "msdisable" if view.enabled else "msenable",
                source.id,
                section.number,
                version=str(source.policy_version),
            )
        ],
        [
            dialog.button(
                "Изменить адрес",
                "msedit",
                source.id,
                section.number,
                version=str(source.policy_version),
            ),
            dialog.button(
                "Удалить", "msdelete", source.id, section.number, version=str(source.policy_version)
            ),
        ],
        [dialog.button("К списку", section.listing)],
    ]
    text = f"{source.display_name}\n{view.url}\n\n{status}"
    if section.kind == SourceKind.EXTERNAL and not {
        SourceOperation.MODEL,
        SourceOperation.STORE,
    }.issubset(source.permissions):
        text += (
            "\n\nРазрешить хранить новые тексты и передавать их поставщику "
            "модели для отбора и подготовки черновиков?"
        )
        rows.insert(
            0,
            [
                dialog.button(
                    "Разрешить анализ",
                    "msanalysis",
                    source.id,
                    section.number,
                    version=str(source.policy_version),
                )
            ],
        )
    if not permits(dialog.principal, _manage(section)):
        rows = rows[-1:]
    return dialog.message(f"{notice}\n\n{text}" if notice else text, *rows)


def _tag_card(
    dialog: _Dialog, section: _Section, tag: EditorialTag, *, notice: str | None = None
) -> TelegramAnswer:
    text = f"{notice}\n\n{tag.name}" if notice else tag.name
    rows = [
        [
            dialog.button("Переименовать", "msedit", tag.id, section.number, version=tag.name),
            dialog.button("Удалить", "msdelete", tag.id, section.number, version=tag.name),
        ],
        [dialog.button("К списку", section.listing)],
    ]
    if not permits(dialog.principal, _manage(section)):
        rows = rows[-1:]
    return dialog.message(text, *rows)


def _prompt(dialog: _Dialog, section: _Section, notice: str | None = None) -> TelegramAnswer:
    if section.kind is None:
        text = "Введите хештег. Например, #MarketIntelligence."
    elif section.kind is SourceKind.DEVELOPMENT:
        text = "Пришлите адрес публичного репозитория."
    else:
        text = "Пришлите публичный адрес страницы, ленты или канала."
    return dialog.message(
        f"{notice}\n\n{text}" if notice else text,
        [dialog.button("Отмена", section.listing)],
    )


def _confirm_delete(
    dialog: _Dialog, section: _Section, target: UUID, version: str, label: str
) -> TelegramAnswer:
    return dialog.message(
        f"{label}\n\nУдалить из списка?",
        [dialog.button("Да, удалить", "msremove", target, section.number, version=version)],
        [dialog.button("Отмена", "mscard", target, section.number)],
    )


async def callback(dialog: _Dialog, action: DialogAction, supplied: str) -> TelegramAnswer:
    listing = _BY_LISTING.get(action.operation)
    if listing is not None:
        if action.target is not None or not dialog.verifies(action, supplied):
            return dialog.stale()
        await dialog.clear()
        return await open_section(dialog, listing.name, action.position)

    section = _section_at(action.position)
    if section is None:
        return dialog.stale()
    authorize(
        dialog.principal, Action.READ_CONTENT if action.operation == "mscard" else _manage(section)
    )
    if action.operation == "msnew":
        if action.target is not None or not dialog.verifies(action, supplied):
            return dialog.stale()
        await dialog.begin("ms_entry", section=section.number)
        return _prompt(dialog, section)

    target = action.target
    if target is None:
        return dialog.stale()
    if section.kind is None:
        return await _tag_action(dialog, action, supplied, section, target)
    return await _source_action(dialog, action, supplied, section, target)


async def _source_action(
    dialog: _Dialog, action: DialogAction, supplied: str, section: _Section, target: UUID
) -> TelegramAnswer:
    source = await get_registered_source(dialog.session, target, _kind(section))
    current = str(source.policy_version)
    version = "navigation" if action.operation == "mscard" else current
    if action.operation == "msremove":
        version = (await removal_preview(dialog.session, source)).confirmation
    if not dialog.verifies(action, supplied, version):
        return dialog.stale()
    await dialog.clear()
    match action.operation:
        case "mscard":
            return _source_card(dialog, section, source)
        case "msedit":
            await dialog.begin(
                "ms_entry", section=section.number, target=str(target), version=current
            )
            return _prompt(dialog, section)
        case "msdelete":
            preview = await removal_preview(dialog.session, source)
            if preview.unconfirmed:
                return _source_card(dialog, section, source, notice=preview.message)
            return dialog.message(
                f"{source_view(source).url}\n\n{preview.message}",
                [
                    dialog.button(
                        "Да, удалить",
                        "msremove",
                        target,
                        section.number,
                        version=preview.confirmation,
                    )
                ],
                [dialog.button("Отмена", "mscard", target, section.number)],
            )
        case "msremove":
            await archive_source(
                dialog.session,
                target,
                dialog.principal,
                kind=_kind(section),
                confirmation=version,
                now=dialog.now,
            )
            return await open_section(dialog, section.name, notice="Источник удалён.")
        case "msanalysis" if section.kind == SourceKind.EXTERNAL:
            permissions = frozenset(map(SourceOperation, source.permissions)) | {
                SourceOperation.STORE,
                SourceOperation.MODEL,
            }
            saved = await update_source(
                dialog.session,
                target,
                SourceUpdate(permissions=permissions),
                dialog.principal,
                kind=section.kind,
            )
            return _source_card(dialog, section, saved, notice="Анализ новых записей разрешён.")
        case "msenable" | "msdisable":
            enabled = action.operation == "msenable"
            saved = await set_source_enabled(
                dialog.session,
                target,
                enabled,
                dialog.principal,
                kind=_kind(section),
                expected_version=source.policy_version,
                now=dialog.now,
            )
            return _source_card(dialog, section, saved)
    return dialog.stale()


async def _tag_action(
    dialog: _Dialog, action: DialogAction, supplied: str, section: _Section, target: UUID
) -> TelegramAnswer:
    tag = await get_tag(dialog.session, target)
    version = "navigation" if action.operation == "mscard" else tag.name
    if not dialog.verifies(action, supplied, version):
        return dialog.stale()
    await dialog.clear()
    match action.operation:
        case "mscard":
            return _tag_card(dialog, section, tag)
        case "msedit":
            await dialog.begin(
                "ms_entry", section=section.number, target=str(target), version=tag.name
            )
            return _prompt(dialog, section)
        case "msdelete":
            return _confirm_delete(dialog, section, target, tag.name, tag.name)
        case "msremove":
            await delete_tag(dialog.session, dialog.principal, target, expected_name=tag.name)
            return await open_section(dialog, section.name, notice="Хештег удалён.")
    return dialog.stale()


async def receive(dialog: _Dialog, state: EditorialBotInput, text: str | None) -> TelegramAnswer:
    section = _section_at(state.data.get("section"))
    if section is None:
        return dialog.stale()
    authorize(dialog.principal, _manage(section))
    if not text or not text.strip():
        return _prompt(dialog, section)
    target = state.data.get("target")
    version = state.data.get("version")
    if section.kind is None:
        try:
            data = TagInput(name=text)
        except ValidationError:
            return _prompt(dialog, section, "Используйте буквы, цифры и знак подчёркивания.")
        if target is None:
            tag = await create_tag(dialog.session, dialog.principal, data)
            notice = "Хештег добавлен."
        else:
            if not isinstance(target, str) or not isinstance(version, str):
                return dialog.stale()
            tag = await rename_tag(
                dialog.session, dialog.principal, UUID(target), data, expected_name=version
            )
            notice = "Имя хештега сохранено."
        await dialog.clear()
        return _tag_card(dialog, section, tag, notice=notice)
    try:
        address = SourceAddress(url=text).url
    except ValidationError:
        return _prompt(dialog, section, "Проверьте адрес.")
    if target is not None and (not isinstance(target, str) or not isinstance(version, str)):
        return dialog.stale()
    return await _save_source(dialog, section, address, target, version)


async def _save_source(
    dialog: _Dialog, section: _Section, address: str, target: str | None, version: object
) -> TelegramAnswer:
    kind = _kind(section)
    if target is not None:
        source = await get_registered_source(dialog.session, UUID(target), kind)
        if str(source.policy_version) != version:
            return dialog.stale()
    else:
        existing = await confirmed_source_at(dialog.session, kind, address)
        if existing is not None:
            await dialog.clear()
            return _source_card(dialog, section, existing, notice="Источник уже есть.")
    assert dialog.session.bind is not None
    sessions = async_sessionmaker(dialog.session.bind, expire_on_commit=False)
    discovered = await discover_source(sessions, kind, address)
    if target is None:
        saved = await register_discovered_source(dialog.session, discovered, dialog.principal)
        notice = "Источник добавлен."
    else:
        assert isinstance(version, str)
        saved = await update_discovered_source(
            dialog.session,
            UUID(target),
            discovered,
            dialog.principal,
            expected_version=int(version),
        )
        notice = "Адрес сохранён."
    await dialog.clear()
    return _source_card(dialog, section, saved, notice=notice)
