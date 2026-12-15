"""Разделы и права редакторских интерфейсов."""

from aelev_media_engine.security.access import Action

MENU = (
    (("overview", "Обзор", None),),
    (
        ("internal-sources", "Внутренние источники", None),
        ("external-sources", "Внешние источники", None),
        ("tags", "Теги", None),
        ("posts", "Посты", None),
        ("distribution", "Медиаплан", Action.MANAGE_PUBLICATIONS),
    ),
    (("reports", "Отчеты", Action.VIEW_REPORTS), ("settings", "Настройки", None)),
    (("profile", "Личный кабинет", None),),
)
SETTINGS_TABS = {
    "installation": ("Параметры системы", Action.MANAGE_SETTINGS),
    "users": ("Пользователи", Action.MANAGE_ACTORS),
    "platforms": ("Площадки и адаптеры", Action.MANAGE_DESTINATIONS),
    "cover": ("Обложка новостей разработки", Action.MANAGE_SETTINGS),
    "languages": ("Языки редакции", Action.MANAGE_LANGUAGES),
}
