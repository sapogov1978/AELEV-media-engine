import asyncio
import json
import logging
from collections import OrderedDict
from dataclasses import dataclass
from time import monotonic

from pydantic import SecretStr

from aelev_media_engine.editorial_bot.photo_transport import (
    EditorialBotTransportError,
    _exchange,
    _json_result,
)
from aelev_media_engine.navigation import MENU, SETTINGS_TABS
from aelev_media_engine.runtime_environment import runtime_environment
from aelev_media_engine.security.access import Action, Principal, permits


@dataclass(frozen=True, slots=True)
class MenuSection:
    title: str
    permission: Action


SECTIONS = {
    name.replace("-", "_"): MenuSection(title, permission or Action.READ_CONTENT)
    for group in MENU
    for name, title, permission in group
}
SUBSECTIONS = {
    name.replace("-", "_"): MenuSection(title, permission)
    for name, (title, permission) in SETTINGS_TABS.items()
}
# Сохранённые кнопки и прежние команды продолжают открывать разделы.
SUBSECTIONS["adapter_requests"] = SUBSECTIONS["platforms"]
SUBSECTIONS["approvals"] = MenuSection("Согласование выпуска", Action.APPROVE_PUBLICATION)
COMMANDS = SECTIONS | SUBSECTIONS
SECTION_ACTIONS = {
    "overview": "overview",
    "internal_sources": "internalsrc",
    "external_sources": "externalsrc",
    "tags": "tagslist",
    "posts": "posts",
    "platforms": "platforms",
    "distribution": "distribution",
    "reports": "reports",
    "settings": "settings",
    "profile": "profile",
    "installation": "installation",
    "cover": "cover",
    "users": "users",
    "adapter_requests": "adapters",
    "languages": "languages",
}
ACTION_SECTIONS = {action: name for name, action in SECTION_ACTIONS.items()}


def visible_sections(principal: Principal) -> list[str]:
    return [name for name, section in SECTIONS.items() if permits(principal, section.permission)]


def command_list(names: tuple[str, ...]) -> list[dict[str, str]]:
    return [{"command": name, "description": SECTIONS[name].title} for name in names] or [
        {"command": "menu", "description": "Открыть меню редакции"}
    ]


async def configure_private_menu(
    token: SecretStr, names: tuple[str, ...] = (), *, chat_id: int | None = None
) -> None:
    commands = command_list(names)
    scope = (
        {"type": "all_private_chats"} if chat_id is None else {"type": "chat", "chat_id": chat_id}
    )
    applied = _json_result(
        await _exchange(
            token,
            method="POST",
            path="/setMyCommands",
            content=json.dumps({"scope": scope, "commands": commands}).encode(),
        )
    )
    verified = _json_result(
        await _exchange(
            token,
            method="POST",
            path="/getMyCommands",
            content=json.dumps({"scope": scope}).encode(),
        )
    )
    if applied is not True or verified != commands:
        raise RuntimeError("Telegram не подтвердил меню редакции")


class PrivateMenus:
    def __init__(self) -> None:
        self._cache: OrderedDict[int, tuple[tuple[str, ...], float]] = OrderedDict()

    async def refresh(self, token: SecretStr, chat_id: int, names: tuple[str, ...]) -> None:
        now = monotonic()
        cached = self._cache.get(chat_id)
        if cached and cached[0] == names and now < cached[1]:
            return
        self._cache[chat_id] = (names, now + 30)
        self._cache.move_to_end(chat_id)
        if len(self._cache) > 4096:
            self._cache.popitem(last=False)
        try:
            await configure_private_menu(token, names, chat_id=chat_id)
        except (RuntimeError, EditorialBotTransportError):
            logging.getLogger(__name__).warning("Telegram не подтвердил команды личного чата")
            return
        if self._cache.get(chat_id) == (names, now + 30):
            self._cache[chat_id] = (names, now + 3600)


if __name__ == "__main__":
    bot_token = runtime_environment().get("AELEV_MEDIA_EDITORIAL_BOT_TOKEN")
    if not bot_token:
        raise SystemExit("Задайте AELEV_MEDIA_EDITORIAL_BOT_TOKEN.")
    asyncio.run(configure_private_menu(SecretStr(bot_token)))
    print("Telegram подтвердил меню личных чатов.")
