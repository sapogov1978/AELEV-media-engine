import asyncio
import json
from dataclasses import dataclass

from pydantic import SecretStr

from aelev_media_engine.editorial_bot.photo_transport import _exchange, _json_result
from aelev_media_engine.runtime_environment import runtime_environment
from aelev_media_engine.security.access import Action


@dataclass(frozen=True, slots=True)
class MenuSection:
    title: str
    permission: Action


SECTIONS = {
    "internal_sources": MenuSection("Внутренние источники", Action.READ_CONTENT),
    "external_sources": MenuSection("Внешние источники", Action.READ_CONTENT),
    "platforms": MenuSection("Площадки", Action.MANAGE_DESTINATIONS),
    "posts": MenuSection("Посты", Action.READ_CONTENT),
    "tags": MenuSection("Хештеги", Action.READ_CONTENT),
    "languages": MenuSection("Языки редакции", Action.MANAGE_LANGUAGES),
    "approvals": MenuSection("Согласование", Action.APPROVE_PUBLICATION),
    "distribution": MenuSection("Выпуск и расписание", Action.MANAGE_PUBLICATIONS),
    "reports": MenuSection("Отчёты", Action.VIEW_REPORTS),
    "users": MenuSection("Пользователи", Action.MANAGE_ACTORS),
}


async def configure_private_menu(token: SecretStr) -> None:
    commands = [
        {"command": name, "description": section.title} for name, section in SECTIONS.items()
    ]
    scope = {"type": "all_private_chats"}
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


if __name__ == "__main__":
    bot_token = runtime_environment().get("AELEV_MEDIA_EDITORIAL_BOT_TOKEN")
    if not bot_token:
        raise SystemExit("Задайте AELEV_MEDIA_EDITORIAL_BOT_TOKEN.")
    asyncio.run(configure_private_menu(SecretStr(bot_token)))
    print(f"Telegram подтвердил пункты меню: {len(SECTIONS)}.")
