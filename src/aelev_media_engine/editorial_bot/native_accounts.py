from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from typing import TYPE_CHECKING, cast
from uuid import UUID

from pydantic import JsonValue, SecretStr, TypeAdapter, ValidationError
from sqlalchemy.exc import IntegrityError

from aelev_media_engine.editorial_bot import native_reports
from aelev_media_engine.editorial_bot.input_state import current_input
from aelev_media_engine.editorial_bot.linking import (
    issue_telegram_invitation,
    revoke_telegram_invitation,
)
from aelev_media_engine.editorial_bot.models import TelegramInvitation
from aelev_media_engine.editorial_bot.settings import EditorialBotSettings
from aelev_media_engine.security.access import Action, authorize, principal_for_actor
from aelev_media_engine.security.api import (
    ActorUpdateRequest,
    LoginName,
    create_actor_account,
    current_administrator,
    lock_actor_administration,
    password_setup_code,
    read_actor_accounts,
    update_actor_account,
)
from aelev_media_engine.security.models import Actor, Role

if TYPE_CHECKING:
    from aelev_media_engine.editorial_bot.commands import _Dialog
    from aelev_media_engine.editorial_bot.dialog_keys import DialogAction
    from aelev_media_engine.editorial_bot.ingress import TelegramAnswer
    from aelev_media_engine.editorial_bot.models import EditorialBotInput

_ROLE_LABELS = {
    Role.AUTHOR: "Автор",
    Role.EDITOR: "Редактор",
    Role.ADMINISTRATOR: "Администратор",
}
_BOT_ROLES = {Role.EDITOR, Role.ADMINISTRATOR}
_LOGIN = TypeAdapter(cast(type[str], LoginName))
_LIMIT = 5


class _Change(StrEnum):
    ROLES = "roles"
    ENABLE = "enable"
    DISABLE = "disable"
    UNLINK = "unlink"
    PASSWORD = "password"
    INVITE = "invite"
    REVOKE = "revoke"


_LABELS = {
    _Change.ROLES: "Изменить роли",
    _Change.ENABLE: "Включить",
    _Change.DISABLE: "Выключить",
    _Change.UNLINK: "Отвязать Telegram",
    _Change.PASSWORD: "Сбросить пароль",
    _Change.INVITE: "Пригласить в Telegram",
    _Change.REVOKE: "Отозвать приглашение",
}


@dataclass(frozen=True, slots=True)
class _Account:
    actor: Actor
    roles: frozenset[Role]
    invitation: TelegramInvitation | None

    def version(self) -> str:
        invitation = self.invitation.token_digest.hex() if self.invitation else ""
        fields = (
            str(self.actor.id),
            str(self.actor.enabled),
            str(self.actor.telegram_user_id),
            self.actor.telegram_username or "",
            self.actor.password_hash,
            invitation,
            *(role.value for role in sorted(self.roles)),
        )
        return sha256("\0".join(fields).encode()).hexdigest()


async def _read_account(dialog: _Dialog, target: UUID, *, lock: bool = False) -> _Account | None:
    actor = await dialog.session.get(Actor, target, with_for_update=lock, populate_existing=True)
    if actor is None:
        return None
    owner = await principal_for_actor(dialog.session, actor)
    invitation = await dialog.session.get(TelegramInvitation, target, populate_existing=True)
    return _Account(actor, owner.roles, invitation)


async def open_section(dialog: _Dialog, name: str, page: int = 0) -> TelegramAnswer:
    if name == "reports":
        authorize(dialog.principal, Action.VIEW_REPORTS)
        return await native_reports.open_section(dialog, page)
    accounts = await read_actor_accounts(
        dialog.session, dialog.principal, offset=page * _LIMIT, limit=_LIMIT + 1
    )
    rows = [[dialog.button("Добавить пользователя", "muadd")]]
    rows.extend(
        [dialog.button(account.login, "muactor", account.actor_id)] for account in accounts[:_LIMIT]
    )
    navigation = []
    if page:
        navigation.append(dialog.button("Назад", "mulist", position=page - 1))
    if len(accounts) > _LIMIT:
        navigation.append(dialog.button("Далее", "mulist", position=page + 1))
    if navigation:
        rows.append(navigation)
    return dialog.message("Пользователи", *rows)


def _account_card(
    dialog: _Dialog, account: _Account, *, notice: str | None = None
) -> TelegramAnswer:
    actor = account.actor
    actions = [_Change.ROLES, _Change.ENABLE if not actor.enabled else _Change.DISABLE]
    if actor.enabled:
        actions.append(_Change.PASSWORD)
    if actor.telegram_user_id is not None:
        actions.append(_Change.UNLINK)
    elif actor.enabled and account.roles.intersection(_BOT_ROLES):
        actions.append(_Change.INVITE)
    if account.invitation is not None:
        actions.append(_Change.REVOKE)
    rows = [
        [
            dialog.button(
                _LABELS[action],
                "muchoose",
                actor.id,
                tuple(_Change).index(action),
                version=account.version(),
            )
        ]
        for action in actions
    ]
    rows.append([dialog.button("К пользователям", "mulist")])
    roles = ", ".join(_ROLE_LABELS[role] for role in sorted(account.roles))
    status = "Учётная запись включена" if actor.enabled else "Учётная запись выключена"
    telegram = (
        "Telegram подключён" if actor.telegram_user_id is not None else "Telegram не подключён"
    )
    text = f"{actor.login}\n{roles}\n{status}. {telegram}."
    if notice:
        text += f"\n\n{notice}"
    return dialog.message(text, *rows)


def _flow_button(
    dialog: _Dialog, flow: UUID, label: str, operation: str, position: int = 0
) -> dict[str, JsonValue]:
    return dialog.button(label, operation, flow, position, version=str(flow))


def _choose_roles(
    dialog: _Dialog, flow: UUID, login: str, roles: frozenset[Role]
) -> TelegramAnswer:
    rows = [
        [_flow_button(dialog, flow, ("✓ " if role in roles else "") + label, "murole", index)]
        for index, (role, label) in enumerate(_ROLE_LABELS.items())
    ]
    if roles:
        rows.append([_flow_button(dialog, flow, "Сохранить", "musave")])
    rows.append([dialog.button("Отмена", "mulist")])
    return dialog.message(f"{login}\nВыберите роли пользователя.", *rows)


async def _start_change(dialog: _Dialog, account: _Account, operation: _Change) -> TelegramAnswer:
    actor = account.actor
    data: dict[str, JsonValue] = {"subject": str(actor.id), "version": account.version()}
    if operation is _Change.ROLES:
        flow = await dialog.begin(
            "mu_roles", **data, login=actor.login, roles=list(sorted(account.roles))
        )
        return _choose_roles(dialog, flow, actor.login, account.roles)
    flow = await dialog.begin("mu_confirm", **data, operation=operation.value)
    description = {
        _Change.ENABLE: "Включить эту учётную запись?",
        _Change.DISABLE: "Выключить эту учётную запись? Текущие сеансы завершатся.",
        _Change.UNLINK: "Отвязать Telegram от этой учётной записи?",
        _Change.PASSWORD: "Сбросить пароль? Текущие сеансы завершатся.",
        _Change.INVITE: "Создать приглашение в Telegram? Прежнее приглашение истечёт.",
        _Change.REVOKE: "Отозвать приглашение в Telegram?",
    }
    return dialog.message(
        f"{actor.login}\n\n{description[operation]}",
        [_flow_button(dialog, flow, "Подтвердить", "musave")],
        [dialog.button("Отмена", "muactor", actor.id)],
    )


def _setup_notice(dialog: _Dialog, login: str, code: SecretStr) -> TelegramAnswer:
    settings = EditorialBotSettings.from_environment()
    rows: list[list[dict[str, JsonValue]]] = []
    if settings.public_origin:
        rows.append(
            [
                {
                    "text": "Установить пароль",
                    "url": settings.public_origin + "/api/v1/auth/password-setup",
                }
            ]
        )
    rows.append([dialog.button("К пользователям", "mulist")])
    return dialog.message(
        f"Логин · {login}\n"
        f"Одноразовый код · {code.get_secret_value()}\n\n"
        "Задайте пароль в форме. Код действует 15 минут. "
        "Передайте пользователю логин и пароль лично.",
        *rows,
    )


def _roles(state: EditorialBotInput) -> frozenset[Role]:
    roles = state.data.get("roles")
    return frozenset(Role(str(role)) for role in roles) if isinstance(roles, list) else frozenset()


async def _save(dialog: _Dialog, state: EditorialBotInput) -> TelegramAnswer:
    await lock_actor_administration(dialog.session)
    admin = await current_administrator(dialog.session, dialog.principal, telegram=True)
    target = state.data.get("subject")
    roles = _roles(state)
    if state.action == "mu_newroles" and roles:
        login = _LOGIN.validate_python(state.data["login"])
        code, marker = password_setup_code(dialog.now)
        try:
            async with dialog.session.begin_nested():
                await create_actor_account(
                    dialog.session,
                    admin,
                    login=login,
                    hashed_password=marker,
                    roles=roles,
                    now=dialog.now,
                )
        except IntegrityError:
            return dialog.message(
                "Такой логин уже используется.",
                [dialog.button("Добавить пользователя", "muadd")],
            )
        await dialog.clear()
        return _setup_notice(dialog, login, code)
    if not isinstance(target, str):
        return dialog.stale()
    account = await _read_account(dialog, UUID(target), lock=True)
    if account is None or account.version() != state.data.get("version"):
        return dialog.stale()
    if state.action == "mu_roles" and roles:
        operation = _Change.ROLES
    elif state.action == "mu_confirm":
        operation = _Change(str(state.data["operation"]))
    else:
        return dialog.stale()
    await dialog.clear()
    actor = account.actor
    if operation is _Change.INVITE:
        invitation = await issue_telegram_invitation(
            dialog.session, admin, actor.id, EditorialBotSettings.from_environment(), now=dialog.now
        )
        return dialog.message(
            f"Приглашение для {actor.login}. Передайте ссылку лично. Она действует 15 минут.",
            [{"text": "Открыть ссылку приглашения", "url": invitation.url}],
            [dialog.button("К пользователю", "muactor", actor.id)],
        )
    if operation is _Change.REVOKE:
        await revoke_telegram_invitation(dialog.session, admin, actor.id, now=dialog.now)
        return dialog.message(
            "Приглашение отозвано.", [dialog.button("К пользователю", "muactor", actor.id)]
        )
    if operation is _Change.PASSWORD:
        code, marker = password_setup_code(dialog.now)
        # Явное значение сохраняет текущее состояние. Общий сервис обновляет доступ и сеансы.
        data = ActorUpdateRequest(enabled=actor.enabled)
        await update_actor_account(
            dialog.session, admin, actor, data, hashed_password=marker, now=dialog.now
        )
        return _setup_notice(dialog, actor.login, code)
    if operation is _Change.ROLES:
        data = ActorUpdateRequest(roles=roles)
    elif operation is _Change.UNLINK:
        data = ActorUpdateRequest(telegram_user_id=None)
    else:
        data = ActorUpdateRequest(enabled=operation is _Change.ENABLE)
    await update_actor_account(
        dialog.session, admin, actor, data, hashed_password=None, now=dialog.now
    )
    return dialog.message("Учётная запись обновлена.", [dialog.button("К пользователям", "mulist")])


async def callback(dialog: _Dialog, action: DialogAction, supplied: str) -> TelegramAnswer:
    if action.operation.startswith("murpt"):
        return await native_reports.callback(dialog, action, supplied)
    authorize(dialog.principal, Action.MANAGE_ACTORS)
    operation = action.operation
    if operation in {"mulist", "muadd", "muactor"}:
        if not dialog.verifies(action, supplied):
            return dialog.stale()
        await dialog.clear()
        if operation == "mulist":
            return await open_section(dialog, "users", action.position)
        if operation == "muadd":
            await dialog.begin("mu_login")
            return dialog.message(
                "Введите логин пользователя.", [dialog.button("Отмена", "mulist")]
            )
        if action.target is not None:
            account = await _read_account(dialog, action.target)
            if account is not None:
                return _account_card(dialog, account)
        return dialog.stale()
    if operation == "muchoose" and action.target is not None and action.position < len(_Change):
        account = await _read_account(dialog, action.target)
        if account is None or not dialog.verifies(action, supplied, account.version()):
            return dialog.stale()
        return await _start_change(dialog, account, tuple(_Change)[action.position])
    state = await current_input(dialog.session, dialog.principal.actor_id, now=dialog.now)
    if (
        state is None
        or action.target != state.id
        or not dialog.verifies(action, supplied, str(state.id))
    ):
        return dialog.stale()
    if operation == "murole" and state.action in {"mu_roles", "mu_newroles"}:
        if action.position >= len(_ROLE_LABELS):
            return dialog.stale()
        roles = _roles(state) ^ {tuple(_ROLE_LABELS)[action.position]}
        flow = await dialog.begin(state.action, **(state.data | {"roles": list(sorted(roles))}))
        return _choose_roles(dialog, flow, str(state.data["login"]), roles)
    if operation == "musave":
        return await _save(dialog, state)
    return dialog.stale()


async def receive(dialog: _Dialog, state: EditorialBotInput, text: str | None) -> TelegramAnswer:
    if state.action.startswith("mu_report"):
        return await native_reports.receive(dialog, state, text)
    authorize(dialog.principal, Action.MANAGE_ACTORS)
    if state.action == "mu_login":
        try:
            login = _LOGIN.validate_python(text or "").lower()
        except ValidationError:
            return dialog.message(
                "Введите логин от 3 до 64 символов. Используйте латинские буквы, цифры, точку, "
                "дефис или знак подчёркивания.",
                [dialog.button("Отмена", "mulist")],
            )
        flow = await dialog.begin("mu_newroles", login=login, roles=[])
        return _choose_roles(dialog, flow, login, frozenset())
    return dialog.message(
        "Продолжите кнопками на предыдущем экране.",
        [dialog.button("К пользователям", "mulist")],
    )
