import hashlib
import hmac
import json
from datetime import timedelta
from urllib.parse import urlencode
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from test_editorial_bot_commands import EditorChat
from test_editorial_bot_ingress import _BOT, _EDITOR, _SECRET, _actor, _bot_buttons
from test_security_api import (
    _BOOTSTRAP_TOKEN,
    _OWNER_PASSWORD,
    _TELEGRAM_USER,
    create_owner,
    csrf,
    login,
)

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial_bot.menu import PrivateMenus
from aelev_media_engine.jobs import utc_now

pytestmark = pytest.mark.postgres
_TOKEN = "123456789:" + "a" * 35


def _launch(user: int, *, age: int = 0) -> dict[str, str]:
    fields = {
        "auth_date": str(int((utc_now() - timedelta(seconds=age)).timestamp())),
        "query_id": uuid4().hex,
        "user": json.dumps({"id": user, "first_name": "Editor"}),
    }
    key = hmac.digest(b"WebAppData", _TOKEN.encode(), "sha256")
    message = "\n".join(f"{k}={v}" for k, v in sorted(fields.items())).encode()
    fields["hash"] = hmac.new(key, message, hashlib.sha256).hexdigest()
    return {"init_data": urlencode(fields)}


async def test_private_forms_use_linked_identity_and_current_permissions(
    migrated_schema: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_USERNAME", _BOT)
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_TOKEN", _TOKEN)
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_WEBHOOK_SECRET", _SECRET)
    monkeypatch.setenv("AELEV_MEDIA_PUBLIC_URL", "https://editor.test")
    scopes: dict[int, tuple[str, ...]] = {}

    async def record_scope(
        self: PrivateMenus, token: SecretStr, chat_id: int, names: tuple[str, ...]
    ) -> None:
        scopes[chat_id] = names

    monkeypatch.setattr(PrivateMenus, "refresh", record_scope)
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)})
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editor.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        operator = await _actor(client, "operator", "operator", _EDITOR)
        client.cookies.clear()
        chat = EditorChat(client)
        settings = await chat.type("/settings")
        assert tuple(_bot_buttons(settings)) == ("Языки редакции", "В меню")
        assert "platforms" not in scopes[_EDITOR]
        profile = await chat.type("/profile")
        url = _bot_buttons(profile)["Изменить профиль"]["web_app"]["url"]
        assert url == "https://editor.test/telegram/forms/profile"
        shell = await client.get(url)
        assert shell.status_code == 200 and "/manage/login" not in shell.text
        assert (await client.post(url, json=_launch(_EDITOR, age=360))).status_code == 401
        assert (await client.post(url, json=_launch(_EDITOR + 1))).status_code == 403
        assert (
            await client.post("/telegram/forms/users", json=_launch(_EDITOR))
        ).status_code == 403
        assert (await client.post(url, json={"init_data": "unsigned"})).status_code == 401
        data = _launch(_EDITOR)
        opened = await client.post(url, json=data)
        assert opened.status_code == 200
        assert (
            "profile-form" in opened.json()["content"] and "sidebar" not in opened.json()["content"]
        )
        assert not opened.cookies and opened.headers["cache-control"] == "no-store"
        assert (await client.post(url, json=data)).status_code == 401
        headers = {"Authorization": "Bearer " + opened.json()["token"]}
        assert (await client.get("/api/v1/auth/profile", headers=headers)).json()[
            "login"
        ] == "operator"
        await login(client, "owner", _OWNER_PASSWORD)
        platform = await client.post(
            "/api/v1/channels",
            headers=csrf(client),
            json={
                "name": "Редакционный канал",
                "adapter": "whatsapp",
                "credential_mode": "separate",
                "destinations": [
                    {"language": code, "enabled": False} for code in ("ru", "en", "sr-Latn")
                ],
            },
        )
        assert platform.status_code == 201, platform.text
        menu = await chat.type("/platforms", user=_TELEGRAM_USER)
        card = await chat.press(menu, "Редакционный канал", user=_TELEGRAM_USER)
        account = await chat.press(card, "Английский · без адреса", user=_TELEGRAM_USER)
        launch = _bot_buttons(account)["Подключить номер по QR-коду"]["web_app"]["url"]
        assert "/telegram/forms/platforms?" in launch
        assert platform.json()["id"] in launch
        opened_pairing = await client.post(launch, json=_launch(_TELEGRAM_USER))
        assert opened_pairing.status_code == 200
        assert opened_pairing.json()["page"] == "platforms"
        client.cookies.clear()
        for section in (
            "overview",
            "posts",
            "installation",
            "users",
            "adapter-requests",
            "platforms",
            "languages",
            "distribution",
        ):
            response = await client.post("/telegram/forms/" + section, json=_launch(_TELEGRAM_USER))
            assert response.status_code == 200, section
            if section in {"platforms", "adapter-requests"}:
                assert response.json()["page"] == "platforms"
                assert 'id="add-platform"' in response.json()["content"]
                assert 'id="adapter-catalog"' in response.json()["content"]
        assert (await client.delete("/api/v1/telegram/profile", headers=headers)).status_code == 204
        assert (await client.get("/api/v1/auth/profile", headers=headers)).status_code == 401
        await login(client, "owner", _OWNER_PASSWORD)
        rebound = await client.patch(
            f"/api/v1/auth/actors/{operator}",
            json={"telegram_user_id": _EDITOR},
            headers=csrf(client),
        )
        assert rebound.status_code == 200
        client.cookies.clear()
        assert (await client.get("/api/v1/auth/profile", headers=headers)).status_code == 401
        assert (await client.post(url, json=_launch(_EDITOR))).status_code == 200
