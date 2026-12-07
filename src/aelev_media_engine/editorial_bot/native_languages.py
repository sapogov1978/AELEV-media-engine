from __future__ import annotations

from typing import TYPE_CHECKING

from aelev_media_engine.editorial.language_settings import (
    LanguageSettingsInput,
    read_language_settings,
    set_language_settings,
)
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.editorial_bot.dialog_views import language_choices, language_name
from aelev_media_engine.security.access import Action, authorize

if TYPE_CHECKING:
    from aelev_media_engine.editorial_bot.commands import _Dialog
    from aelev_media_engine.editorial_bot.dialog_keys import DialogAction
    from aelev_media_engine.editorial_bot.ingress import TelegramAnswer
    from aelev_media_engine.editorial_bot.models import EditorialBotInput

_PAGE = 8


async def open_section(dialog: _Dialog, name: str, page: int = 0) -> TelegramAnswer:
    authorize(dialog.principal, Action.MANAGE_LANGUAGES)
    profile = await read_language_settings(dialog.session)
    rows = []
    version = str(profile.version)
    for index, tag in enumerate(profile.languages[page * _PAGE : (page + 1) * _PAGE], page * _PAGE):
        if tag != profile.primary_language:
            title = language_name(tag)
            rows.append(
                [
                    dialog.button(f"Основной · {title}", "mlmain", position=index, version=version),
                    dialog.button(f"Убрать · {title}", "mlremove", position=index, version=version),
                ]
            )
    navigation = []
    if page:
        navigation.append(dialog.button("Назад", "mllist", position=page - 1))
    if (page + 1) * _PAGE < len(profile.languages):
        navigation.append(dialog.button("Далее", "mllist", position=page + 1))
    if navigation:
        rows.append(navigation)
    rows.append([dialog.button("Добавить язык", "mlnew", version=version)])
    return dialog.message(
        f"Языки редакции\nОсновной · {language_name(profile.primary_language)}", *rows
    )


async def callback(dialog: _Dialog, action: DialogAction, supplied: str) -> TelegramAnswer:
    authorize(dialog.principal, Action.MANAGE_LANGUAGES)
    if action.operation == "mllist" and dialog.verifies(action, supplied):
        await dialog.clear()
        return await open_section(dialog, "languages", action.position)
    profile = await read_language_settings(dialog.session)
    if not dialog.verifies(action, supplied, str(profile.version)):
        return dialog.stale()
    available = tuple(tag for tag in language_choices() if tag not in profile.languages)
    if action.operation == "mlnew":
        page = action.position
        version = str(profile.version)
        rows = [
            [dialog.button(language_name(tag), "mladd", position=index, version=version)]
            for index, tag in enumerate(available[page * _PAGE : (page + 1) * _PAGE], page * _PAGE)
        ]
        steps = []
        if page:
            steps.append(dialog.button("Назад", "mlnew", position=page - 1, version=version))
        if (page + 1) * _PAGE < len(available):
            steps.append(dialog.button("Далее", "mlnew", position=page + 1, version=version))
        if steps:
            rows.append(steps)
        rows.append([dialog.button("Ввести код языка", "mlcustom", version=version)])
        rows.append([dialog.button("К языкам редакции", "mllist")])
        return dialog.message("Выберите язык для редакции.", *rows)
    if action.operation == "mlcustom":
        await dialog.begin("ml_entry", version=profile.version)
        return dialog.message(
            "Отправьте код языка. Например, fr для французского или pt-BR для португальского.",
            [dialog.button("Отмена", "mllist")],
        )
    if action.operation == "mladd" and action.position < len(available):
        await set_language_settings(
            dialog.session,
            dialog.principal,
            LanguageSettingsInput(
                expected_version=profile.version,
                primary_language=profile.primary_language,
                languages=(*profile.languages, available[action.position]),
            ),
        )
        return await open_section(dialog, "languages")
    if action.position >= len(profile.languages) or action.operation not in {"mlmain", "mlremove"}:
        return dialog.stale()
    selected = profile.languages[action.position]
    languages = tuple(
        tag for tag in profile.languages if tag != selected or action.operation == "mlmain"
    )
    primary = selected if action.operation == "mlmain" else profile.primary_language
    await set_language_settings(
        dialog.session,
        dialog.principal,
        LanguageSettingsInput(
            expected_version=profile.version,
            primary_language=primary,
            languages=languages,
        ),
    )
    await dialog.clear()
    return await open_section(dialog, "languages")


async def receive(dialog: _Dialog, state: EditorialBotInput, text: str | None) -> TelegramAnswer:
    authorize(dialog.principal, Action.MANAGE_LANGUAGES)
    profile = await read_language_settings(dialog.session)
    if not isinstance(text, str) or state.data["version"] != profile.version:
        return dialog.stale()
    try:
        language = Language(text)
    except ValueError:
        return dialog.message("Проверьте код языка. Например, fr или pt-BR.")
    if language not in profile.languages:
        await set_language_settings(
            dialog.session,
            dialog.principal,
            LanguageSettingsInput(
                expected_version=profile.version,
                primary_language=profile.primary_language,
                languages=(*profile.languages, language),
            ),
        )
    await dialog.clear()
    return await open_section(dialog, "languages")
