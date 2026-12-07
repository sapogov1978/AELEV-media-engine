import asyncio
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from test_analytics_collection import confirmed_attempt as confirmed_attempt
from test_analytics_reports import _snapshot
from test_editorial_bot_commands import EditorChat
from test_editorial_bot_ingress import _EDITOR, _bot_buttons
from test_editorial_bot_ingress import editorial_bot_client as editorial_bot_client
from test_publication_targets import Sessions
from test_publication_targets import publication_client as publication_client
from test_security_api import _OWNER_PASSWORD, _TELEGRAM_USER, create_owner, login

from aelev_media_engine.analytics.collection import collect_snapshot
from aelev_media_engine.analytics.models import AnalyticsPublication
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.models import Actor

pytestmark = pytest.mark.postgres
_SETUP = "/api/v1/auth/password-setup"


async def test_account_management_stays_in_bot_and_enrolls_password_once(
    editorial_bot_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    chat = EditorChat(client)

    listing = await chat.type("/users", user=_TELEGRAM_USER)
    assert "Добавить пользователя" in _bot_buttons(listing)
    owner = await chat.press(listing, "owner", user=_TELEGRAM_USER)
    disable = await chat.press(owner, "Выключить", user=_TELEGRAM_USER)
    rejected = await chat.press(disable, "Подтвердить", user=_TELEGRAM_USER)
    assert "Требуется действующий администратор" in rejected["text"]

    prompt = await chat.press(listing, "Добавить пользователя", user=_TELEGRAM_USER)
    assert "Введите логин" in prompt["text"]
    select_roles = await chat.type("new-admin", user=_TELEGRAM_USER)
    selected = await chat.press(select_roles, "Администратор", user=_TELEGRAM_USER)
    enrollment = await chat.press(selected, "Сохранить", user=_TELEGRAM_USER)
    code = enrollment["text"].split("Одноразовый код · ")[1].splitlines()[0]
    assert len(code) == 43
    assert _bot_buttons(enrollment)["Установить пароль"]["url"] == "https://editor.test" + _SETUP
    async with database_sessions() as session:
        actor = await session.scalar(select(Actor).where(Actor.login == "new-admin"))
        assert actor is not None and code not in actor.password_hash

    rejected_login = await client.post(
        "/api/v1/auth/login", json={"login": "new-admin", "password": code}
    )
    assert rejected_login.status_code == 401
    owner = await chat.press(listing, "owner", user=_TELEGRAM_USER)
    disable = await chat.press(owner, "Выключить", user=_TELEGRAM_USER)
    rejected = await chat.press(disable, "Подтвердить", user=_TELEGRAM_USER)
    assert "Требуется действующий администратор" in rejected["text"]
    page = await client.get(_SETUP)
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    assert "form-action 'self'" in page.headers["content-security-policy"]
    entered = {"login": "new-admin", "setup_code": code, "password": "new-admin-password"}
    setup = await client.post(_SETUP, data=entered)
    assert setup.status_code == 200 and "Пароль установлен" in setup.text
    assert code not in setup.text and entered["password"] not in setup.text
    assert (await client.post(_SETUP, json=entered)).status_code == 401
    await login(client, entered["login"], entered["password"])

    listing = await chat.type("/users", user=_TELEGRAM_USER)
    account = await chat.press(listing, "new-admin", user=_TELEGRAM_USER)
    invite = await chat.press(account, "Пригласить в Telegram", user=_TELEGRAM_USER)
    made = await chat.press(invite, "Подтвердить", user=_TELEGRAM_USER)
    url = _bot_buttons(made)["Открыть ссылку приглашения"]["url"]
    token = parse_qs(urlsplit(url).query)["start"][0]
    joined = await chat.type(f"/start {token}", user=_EDITOR)
    assert "подключён" in joined["text"]
    assert "Пользователи" in (await chat.type("/users", user=_EDITOR))["text"]
    source_section = await chat.type("/internal_sources", user=_EDITOR)
    assert "Добавить источник" in _bot_buttons(source_section)

    stale = await chat.press(account, "Сбросить пароль", user=_TELEGRAM_USER)
    assert "Кнопка устарела" in stale["text"]
    listing = await chat.type("/users", user=_TELEGRAM_USER)
    updated = await chat.press(listing, "new-admin", user=_TELEGRAM_USER)
    reset = await chat.press(updated, "Сбросить пароль", user=_TELEGRAM_USER)
    new_setup = await chat.press(reset, "Подтвердить", user=_TELEGRAM_USER)
    assert (await client.get("/api/v1/auth/session")).status_code == 401
    new_code = new_setup["text"].split("Одноразовый код · ")[1].splitlines()[0]
    assert new_code != code
    replacement = entered | {"setup_code": new_code, "password": "another-strong-password"}
    replies = await asyncio.gather(*(client.post(_SETUP, json=replacement) for _ in range(2)))
    assert sorted(reply.status_code for reply in replies) == [204, 401]
    assert (
        await client.post(
            "/api/v1/auth/login", json={"login": entered["login"], "password": entered["password"]}
        )
    ).status_code == 401


async def test_reports_show_aggregates_publications_and_snapshots_in_bot(
    editorial_bot_client: AsyncClient, confirmed_attempt: UUID, database_sessions: Sessions
) -> None:
    await collect_snapshot(database_sessions, confirmed_attempt, uuid4(), {})
    now = utc_now()
    async with database_sessions.begin() as session:
        publication = await session.get_one(AnalyticsPublication, confirmed_attempt)
        publication.confirmed_at = now - timedelta(minutes=1)
        publication.title = "Тестовая публикация для отчёта"
        session.add(_snapshot(now, confirmed_attempt, 120, 12))

    chat = EditorChat(editorial_bot_client)
    first = await chat.type("/reports", user=_TELEGRAM_USER)
    assert "Отчёт · Неделя" in first["text"]
    assert "Показы · доступно для 1 из 1" in first["text"]
    monthly = await chat.press(first, "Месяц", user=_TELEGRAM_USER)
    language = await chat.press(monthly, "По языкам", user=_TELEGRAM_USER)
    assert "Отчёт · Месяц" in language["text"] and "Русский" in language["text"]
    choose = await chat.press(language, "Выбрать дату", user=_TELEGRAM_USER)
    assert "ДД.ММ.ГГГГ" in choose["text"]
    custom = await chat.type(
        now.astimezone(ZoneInfo("Europe/Belgrade")).strftime("%d.%m.%Y"), user=_TELEGRAM_USER
    )
    assert "Переходы" in custom["text"]
    past = await chat.press(custom, "История публикаций", user=_TELEGRAM_USER)
    [label] = [
        name for name in _bot_buttons(past) if name.startswith("Тестовая публикация для отчёта")
    ]
    card = await chat.press(past, label, user=_TELEGRAM_USER)
    assert "Архивное имя площадки" in card["text"]
    measured = await chat.press(card, "Показать замеры", user=_TELEGRAM_USER)
    assert "Показы · 120" in measured["text"]
    assert "Переходы · 12" in measured["text"]
