import base64
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from test_editorial_bot_commands import EditorChat
from test_editorial_bot_ingress import _EDITOR, _actor, _bot_buttons
from test_editorial_bot_ingress import editorial_bot_client as editorial_bot_client
from test_publication_targets import Sessions
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.adapters.telegram import publisher
from aelev_media_engine.adapters.telegram.bot_api import TelegramMethod
from aelev_media_engine.editorial_bot.models import EditorialBotInput
from aelev_media_engine.job_models import Job
from aelev_media_engine.publication.control_worker import CONTROL_DELIVERY_KIND
from aelev_media_engine.publication.models import PublicationAccountBinding
from aelev_media_engine.security.models import Credential

pytestmark = pytest.mark.postgres


async def test_viber_prompts_explain_invitation_link_and_credentials(
    editorial_bot_client: AsyncClient,
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor", "editor", _EDITOR)
    chat = EditorChat(client)
    await chat.press(await chat.type("/platforms"), "Добавить площадку")
    card = await chat.press(await chat.type("Редакция"), "Добавить")
    adapters = await chat.press(card, "Выбрать адаптер")
    if "viber" not in _bot_buttons(adapters):
        adapters = await chat.press(adapters, "Далее")
    card = await chat.press(adapters, "viber")
    language = await chat.press(card, "Русский · без адреса")
    prompt = await chat.press(language, "Задать адрес")
    assert "Ссылка-приглашение Viber" in prompt["text"]
    assert "«Ссылка на канал» → «Копировать ссылку»" in prompt["text"]
    language = await chat.type("https://invite.viber.com/?g2=fixture1234")
    card = await chat.press(language, "К площадке")
    access = await chat.press(card, "Задать общий доступ")
    assert "Инструменты разработчика" in access["text"]
    assert "суперадминистратору" in access["text"]
    assert "название из заголовка" in access["text"]


async def test_private_platform_menu_picks_adapter_from_account_address(
    editorial_bot_client: AsyncClient,
) -> None:
    await create_owner(editorial_bot_client)
    await login(editorial_bot_client, "owner", _OWNER_PASSWORD)
    await _actor(editorial_bot_client, "editor", "editor", _EDITOR)
    chat = EditorChat(editorial_bot_client)
    menu = await chat.type("/platforms")
    assert "Пока нет площадок" in menu["text"]
    assert all("url" not in item for item in _bot_buttons(menu).values())

    await chat.press(menu, "Добавить площадку")
    card = await chat.press(await chat.type("Редакция"), "Добавить")
    assert "Площадка добавлена" in card["text"]
    language = await chat.press(card, "Русский · без адреса")
    await chat.press(language, "Задать адрес")
    language = await chat.type("https://t.me/fixture_editorial_ru")
    assert "Адрес сохранён" in language["text"]
    assert "Назначение выключено" in language["text"]
    language = await chat.press(language, "Включить")
    assert "Назначение включено" in language["text"]

    menu = await chat.type("/platforms")
    requests = await chat.press(menu, "Заявки на адаптеры")
    assert "Заявок на адаптеры нет" in requests["text"]
    platform = await chat.press(menu, "Редакция")
    assert "Адаптер — telegram" in platform["text"]
    stale = chat.button_event(platform, "Выключить площадку")
    await chat.press(platform, "Переименовать")
    changed = await chat.type("Новая редакция")
    assert "Название сохранено" in changed["text"]
    assert "Кнопка устарела" in (await chat.deliver(stale))["text"]

    assert "Адаптер — telegram" in changed["text"]
    statistics = await chat.press(changed, "Сбор статистики")
    assert "Просмотры публичных постов" in statistics["text"]
    assert "Отдельный доступ не нужен" in statistics["text"]
    changed = await chat.press(statistics, "К площадке")
    modes = await chat.press(changed, "Режим доступа")
    assert "✓ Один доступ для всех языков" in _bot_buttons(modes)
    configured = await chat.press(modes, "Отдельный доступ для каждого языка")
    assert "Задать общий доступ" not in _bot_buttons(configured)
    [platform_view] = (await editorial_bot_client.get("/api/v1/channels")).json()
    assert platform_view["credential_mode"] == "separate"
    destinations = platform_view["destinations"]
    assert {item["language"] for item in destinations} == {"ru", "en", "sr-Latn"}
    assert [item["language"] for item in destinations if item["enabled"]] == ["ru"]


@pytest.mark.parametrize("immediate", [False, True], ids=["scheduled", "now"])
async def test_private_platform_credentials_are_masked_and_control_post_requires_approval(
    immediate: bool,
    editorial_bot_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "AELEV_MEDIA_CREDENTIAL_KEYS_JSON",
        json.dumps({"test": base64.b64encode(bytes(32)).decode()}),
    )
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY", "test")
    secret = uuid4().hex
    sent = []

    async def call_bot(
        method: TelegramMethod,
        parameters: Mapping[str, object],
        *,
        setup_token: SecretStr | None = None,
        **kwargs: object,
    ) -> dict[str, object]:
        if setup_token is not None:
            assert setup_token.get_secret_value() == secret
        else:
            assert kwargs.get("credential") is not None
        if method == "sendMessage":
            sent.append(parameters["text"])
            return {}
        if method == "getMe":
            return {"id": 93, "is_bot": True}
        if method == "getChat":
            return {"id": -1001, "type": "channel", "username": "fixture_editorial_ru"}
        assert method == "getChatMember", (method, parameters, kwargs)
        return {"status": "administrator", "can_post_messages": True}

    monkeypatch.setattr(publisher, "call_telegram_bot", call_bot)
    await create_owner(editorial_bot_client)
    await login(editorial_bot_client, "owner", _OWNER_PASSWORD)
    actor_id = await _actor(editorial_bot_client, "editor", "editor", _EDITOR)
    chat = EditorChat(editorial_bot_client)
    await chat.press(await chat.type("/platforms"), "Добавить площадку")
    card = await chat.press(await chat.type("Редакция"), "Добавить")
    card = await chat.press(await chat.press(card, "Выбрать адаптер"), "telegram")
    await chat.press(await chat.press(card, "Русский · без адреса"), "Задать адрес")
    language = await chat.press(await chat.type("https://t.me/fixture_editorial_ru"), "Включить")
    assert "Задать доступ" not in _bot_buttons(language)
    card = await chat.press(language, "К площадке")
    prompt = await chat.press(card, "Задать общий доступ")
    assert "Токен бота Telegram" in prompt["text"]
    configured = await chat.type(secret)
    assert "Доступ настроен" in configured["text"]
    assert secret not in str(configured)
    async with database_sessions() as session:
        assert await session.get(EditorialBotInput, actor_id) is None
        binding = await session.scalar(select(PublicationAccountBinding))
        assert binding is not None
        record = await session.get(Credential, binding.credential_id)
        assert record is not None and record.ciphertext and secret.encode() not in record.ciphertext
    language = await chat.press(configured, "Русский · включён")
    route = await chat.press(language, "Проверить маршрут")
    [platform] = (await editorial_bot_client.get("/api/v1/channels")).json()
    [destination] = [item for item in platform["destinations"] if item["language"] == "ru"]
    route_path = f"/api/v1/channels/control-routes/{destination['control_route_id']}"
    panel = await editorial_bot_client.get(f"{route_path}/panel")
    assert panel.status_code == 200 and panel.json()["approval"] is None
    title = await chat.press(route, "Подготовить контрольный пост")
    await chat.press(title, "Без заголовка")
    first = "Безопасное контрольное сообщение."
    second = "Длинный раздел\n" + "а" * 2800
    date = await chat.type(first)
    await chat.press(date, "Добавить продолжение")
    date = await chat.type(second)
    if immediate:
        preview = await chat.press(date, "Отправить сейчас")
        assert "Отправка сразу после согласования." in preview["text"]
    else:
        preview = await chat.type(
            (datetime.now(UTC) + timedelta(days=1)).strftime("%d.%m.%Y %H:%M")
        )
    assert first in preview["text"]
    assert "Согласовать контрольный пост" not in _bot_buttons(preview)
    preview = await chat.press(preview, "Далее")
    assert _bot_buttons(preview)["Проверить адрес аккаунта"]["url"] == (
        "https://t.me/fixture_editorial_ru"
    )
    async with database_sessions() as session:
        assert await session.scalar(select(Job.id).where(Job.kind == CONTROL_DELIVERY_KIND)) is None
    result = await chat.press(preview, "Согласовать контрольный пост")
    assert (
        "Запрос на немедленную отправку принят"
        if immediate
        else "Контрольный пост поставлен в очередь"
    ) in result["text"]
    async with database_sessions() as session:
        assert (
            await session.scalar(select(Job.id).where(Job.kind == CONTROL_DELIVERY_KIND))
            is not None
        )
    panel = (await editorial_bot_client.get(f"{route_path}/panel")).json()
    assert panel["adapter_available"] is True
    approval = panel["approval"]
    assert approval["text"] == f"{first}\n\n{second}"
    if immediate:
        assert approval["attempt_state"] == "unknown"
        refreshed = await chat.press(result, "Обновить")
        next_test = await chat.press(refreshed, "Подготовить новый контрольный пост")
        assert "Для проверки согласуйте отдельный контрольный пост." in next_test["text"]
        assert sent == [approval["text"]]
        return
    assert not sent
    assert approval["job_state"] == "queued"
    revoked = await editorial_bot_client.delete(
        f"{route_path}/approvals/{approval['id']}", headers=csrf(editorial_bot_client)
    )
    assert revoked.status_code == 204
    assert "Согласование отозвано" in (await chat.press(result, "Обновить"))["text"]


async def test_bot_opens_the_selected_x_account_in_the_secure_panel(
    editorial_bot_client: AsyncClient,
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor", "editor", _EDITOR)
    result = await client.post(
        "/api/v1/channels",
        headers=csrf(client),
        json={
            "name": "Редакция X",
            "destinations": [
                {"language": "ru", "url": "https://x.com/editor_ru", "enabled": True},
                {"language": "en", "enabled": False},
                {"language": "sr-Latn", "enabled": False},
            ],
        },
    )
    assert result.status_code == 201, result.text
    platform = result.json()
    destination = next(item for item in platform["destinations"] if item["language"] == "ru")
    chat = EditorChat(client)
    card = await chat.press(await chat.type("/platforms"), platform["name"])
    common = _bot_buttons(card)["Подключить через X"]
    base = f"https://editor.test/manage/settings/platforms#platform-{platform['id']}/access-"
    assert common == {"text": "Подключить через X", "url": base + "shared"}
    mode = await chat.press(card, "Режим доступа")
    changed = await chat.press(mode, "Отдельный доступ для каждого языка")
    ru = await chat.press(changed, "Русский · включён")
    local = _bot_buttons(ru)["Подключить через X"]
    assert local == {"text": "Подключить через X", "url": base + destination["id"]}
    assert "access_token" not in ru["text"]
    assert (await client.get(local["url"])).status_code == 200
    client.cookies.clear()
    locked = await client.get(local["url"])
    assert (
        locked.status_code == 303
        and locked.headers["location"] == "/manage/login?section=platforms"
    )


async def test_bot_deletion_requires_confirmation_for_current_platform_version(
    editorial_bot_client: AsyncClient,
) -> None:
    client = editorial_bot_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor", "editor", _EDITOR)
    chat = EditorChat(client)
    await chat.press(await chat.type("/platforms"), "Добавить площадку")
    card = await chat.press(await chat.type("Стенд"), "Добавить")
    prompt = await chat.press(card, "Удалить площадку")
    assert "«Стенд»" in prompt["text"]
    stale = chat.button_event(prompt, "Подтвердить удаление")
    card = await chat.press(prompt, "Отмена")
    assert len((await client.get("/api/v1/channels")).json()) == 1
    await chat.press(card, "Переименовать")
    card = await chat.type("Новый стенд")
    assert "Кнопка устарела" in (await chat.deliver(stale))["text"]
    prompt = await chat.press(card, "Удалить площадку")
    menu = await chat.press(prompt, "Подтвердить удаление")
    assert "Пока нет площадок" in menu["text"]
    assert (await client.get("/api/v1/channels")).json() == []
