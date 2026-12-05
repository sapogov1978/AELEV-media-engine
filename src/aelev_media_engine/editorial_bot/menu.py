import asyncio
import json
import os
from dataclasses import dataclass

from pydantic import SecretStr

from aelev_media_engine.editorial_bot.photo_transport import _exchange, _json_result
from aelev_media_engine.security.access import Action


@dataclass(frozen=True, slots=True)
class MenuSection:
    title: str
    permission: Action
    page: str | None = None


SECTIONS = {
    "internal_sources": MenuSection(
        "Внутренние источники", Action.MANAGE_SOURCES, "internal-sources"
    ),
    "external_sources": MenuSection("Внешние источники", Action.MANAGE_SOURCES, "external-sources"),
    "platforms": MenuSection("Площадки", Action.MANAGE_DESTINATIONS, "platforms"),
    "posts": MenuSection("Посты", Action.MANAGE_PUBLICATIONS),
    "tags": MenuSection("Хештеги", Action.MANAGE_PUBLICATIONS, "tags"),
    "approvals": MenuSection("Согласование", Action.APPROVE_PUBLICATION),
    "distribution": MenuSection("Выпуск и расписание", Action.MANAGE_PUBLICATIONS),
    "reports": MenuSection("Отчёты", Action.VIEW_REPORTS, "reports"),
    "users": MenuSection("Пользователи", Action.MANAGE_ACTORS, "users"),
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
    bot_token = os.environ.get("AELEV_MEDIA_EDITORIAL_BOT_TOKEN")
    if not bot_token:
        raise SystemExit("Задайте AELEV_MEDIA_EDITORIAL_BOT_TOKEN.")
    asyncio.run(configure_private_menu(SecretStr(bot_token)))
    print(f"Telegram подтвердил пункты меню: {len(SECTIONS)}.")
