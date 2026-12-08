"""Разделы и права редакторских интерфейсов."""

from aelev_media_engine.security.access import Action

MENU = (
    (("overview", "Обзор", None),),
    (
        ("internal-sources", "Внутренние источники", None),
        ("external-sources", "Внешние источники", None),
        ("tags", "Теги", None),
        ("posts", "Посты", None),
        ("platforms", "Площадки", Action.MANAGE_DESTINATIONS),
        ("distribution", "Медиаплан", Action.MANAGE_PUBLICATIONS),
    ),
    (("reports", "Отчеты", Action.VIEW_REPORTS), ("settings", "Настройки", None)),
    (("profile", "Личный кабинет", None),),
)
SETTINGS_TABS = {
    "installation": ("Параметры системы", Action.MANAGE_SETTINGS),
    "users": ("Пользователи", Action.MANAGE_ACTORS),
    "adapter-requests": ("Адаптеры к площадкам", Action.MANAGE_DESTINATIONS),
    "languages": ("Языки редакции", Action.MANAGE_LANGUAGES),
}
