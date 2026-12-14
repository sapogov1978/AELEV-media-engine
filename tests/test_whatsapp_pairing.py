import asyncio
import gzip
from base64 import b64encode
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from conftest import editor_principal
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from test_editorial_bot_commands import EditorChat
from test_editorial_bot_forms import _TOKEN, _launch
from test_editorial_bot_ingress import _BOT, _EDITOR, _SECRET, _actor, _bot_buttons
from test_publication_targets import Sessions, _register
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login
from test_security_api import client as client
from test_security_api import web_app as web_app
from test_telegram_publication_runtime import vault_settings as vault_settings

from aelev_media_engine.adapters.whatsapp import pairing, transport
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial_bot.menu import PrivateMenus
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.control_route_schemas import ControlApprovalInput
from aelev_media_engine.publication.control_routes import (
    approve_control_route,
    read_control_route,
    record_control_observation,
    reserve_control_attempt,
)
from aelev_media_engine.publication.control_transport import ControlObservation
from aelev_media_engine.security.models import Credential

pytestmark = pytest.mark.postgres
_CHANNELS = "/api/v1/channels"
_START = "/api/v1" + pairing.START_PATH
_STATUS = "/api/v1" + pairing.STATUS_PATH
_EN_CODE = "0029VsEnglishNews555555"
_RU_CODE = "0029VsRussianNews444444"
_SR_CODE = "0029VsSerbianNews333333"
_QR = "data:image/png;base64,iVBORw0KGgo="
_SNAPSHOT = b64encode(gzip.compress(b"test-only-whatsapp-snapshot")).decode()


class FixtureProcess:
    def __init__(self) -> None:
        self.frames: asyncio.Queue[transport.PairingFrame] = asyncio.Queue()
        self.frames.put_nowait(transport.PairingFrame(event="qr", qr=_QR, expires_in=60))
        self.closed = asyncio.Event()

    async def read(self) -> transport.PairingFrame:
        return await self.frames.get()

    async def close(self) -> None:
        self.closed.set()


def _platform_data(mode: str) -> dict[str, Any]:
    return {
        "name": "WhatsApp Test",
        "credential_mode": mode,
        "destinations": [
            {"language": "en", "url": f"https://whatsapp.com/channel/{_EN_CODE}"},
            {"language": "ru", "url": f"https://whatsapp.com/channel/{_RU_CODE}"},
            {"language": "sr-Latn", "enabled": False},
        ],
    }


@pytest.mark.parametrize("mode", ["shared", "separate"])
async def test_pairing_saves_only_authorized_device_scope(
    vault_settings: None,
    client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    # Подменяем только процесс, который получает код и сеанс от WhatsApp.
    process = FixtureProcess()
    targets = (_EN_CODE, _RU_CODE) if mode == "shared" else (_EN_CODE,)
    starts = []

    async def start(codes: tuple[str, ...]) -> FixtureProcess:
        starts.append(codes)
        assert codes == targets
        return process

    monkeypatch.setattr(transport, "available", lambda: True)
    monkeypatch.setattr(transport, "start_pairing", start)
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, _platform_data(mode))
    assert platform["adapter"] == "whatsapp"
    adapters = (await client.get(f"{_CHANNELS}/adapters")).json()
    adapter = next(item for item in adapters if item["key"] == "whatsapp")
    assert adapter["device_link"]["status_path"] == pairing.STATUS_PATH
    assert adapter["fields"] == []

    language = None if mode == "shared" else "en"
    data = {
        "platform_id": platform["id"],
        "expected_version": platform["version"],
        "language": language,
    }
    response = await client.post(_START, json=data)
    assert response.status_code == 403
    response = await client.post(_START, headers=csrf(client), json=data)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["status"] == "starting"
    attempt = response.json()["attempt"]
    repeated_start = await client.post(_START, headers=csrf(client), json=data)
    assert repeated_start.json()["attempt"] == attempt

    poll = {**data, "attempt": attempt}
    response = await client.post(_STATUS, json=poll)
    assert response.status_code == 403
    response = await client.post(_STATUS, headers=csrf(client), json=poll)
    assert response.json()["qr"] == _QR
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    response = await client.post(_STATUS, headers=csrf(client), json={**poll, "language": "ru"})
    assert response.status_code == 409 and _QR not in response.text
    response = await client.post(
        _STATUS, headers=csrf(client), json={**poll, "expected_version": platform["version"] + 1}
    )
    assert response.status_code == 409 and _QR not in response.text

    token = await client.post(
        "/api/v1/auth/token", json={"login": "owner", "password": _OWNER_PASSWORD}
    )
    other_session = {"Authorization": f"Bearer {token.json()['access_token']}"}
    response = await client.post(_STATUS, headers=other_session, json=poll)
    assert response.status_code == 409 and _QR not in response.text

    direct = _platform_data(mode)
    fields = {"device": str(uuid4())}
    if mode == "shared":
        direct["credentials"] = fields
    else:
        direct["destinations"][0]["credentials"] = fields
    response = await client.put(
        f"{_CHANNELS}/{platform['id']}",
        headers=csrf(client),
        json={**direct, "expected_version": platform["version"]},
    )
    assert response.status_code == 422
    assert "Подключите устройство" in response.json()["detail"]

    process.frames.put_nowait(
        transport.PairingFrame(
            event="linked",
            session=SecretStr(_SNAPSHOT),
            channels=tuple(
                transport.Channel(code=code, jid=f"{index}@newsletter", name="Test channel")
                for index, code in enumerate(targets, start=1)
            ),
        )
    )
    await asyncio.wait_for(process.closed.wait(), timeout=2)
    responses = await asyncio.gather(
        client.post(_STATUS, headers=csrf(client), json=poll),
        client.post(_STATUS, headers=csrf(client), json=poll),
    )
    for linked in responses:
        assert linked.status_code == 200, linked.text
        assert linked.json()["status"] == "linked"
        assert _SNAPSHOT not in linked.text
        assert _QR not in linked.text
    assert starts == [targets]

    result = (await client.get(_CHANNELS)).json()[0]
    assert result["version"] == platform["version"] + 1
    assert result["shared_credentials_configured"] == (mode == "shared")
    assert {
        item["language"]: item["credentials_configured"] for item in result["destinations"]
    } == {"en": True, "ru": mode == "shared", "sr-Latn": False}
    async with database_sessions() as session:
        saved = (
            await session.scalars(
                select(Credential).where(Credential.operation == "device_session")
            )
        ).one()
        assert saved.provider == "whatsapp" and saved.ciphertext is not None
        assert _SNAPSHOT.encode() not in saved.ciphertext


@pytest.mark.parametrize(("pending", "change"), [(False, "address"), (True, "disable")])
async def test_rename_and_other_language_changes_keep_whatsapp_control(
    vault_settings: None,
    client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    pending: bool,
    change: str,
) -> None:
    monkeypatch.setattr(transport, "available", lambda: True)
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(client, database_sessions)
    data = _platform_data("separate")
    data["destinations"][0] = {"language": "en", "enabled": False}
    platform = await _register(client, data)
    path = f"{_CHANNELS}/{platform['id']}"

    async def link(language: str, code: str) -> dict[str, Any]:
        process = FixtureProcess()
        start = AsyncMock(return_value=process)
        monkeypatch.setattr(transport, "start_pairing", start)
        request = {
            "platform_id": platform["id"],
            "expected_version": platform["version"],
            "language": language,
        }
        started = await client.post(_START, headers=csrf(client), json=request)
        assert started.status_code == 200, started.text
        process.frames.put_nowait(
            transport.PairingFrame(
                event="linked",
                session=SecretStr(_SNAPSHOT),
                channels=(transport.Channel(code=code, jid="123@newsletter", name="Test"),),
            )
        )
        await asyncio.wait_for(process.closed.wait(), timeout=2)
        start.assert_awaited_once_with((code,))
        linked = await client.post(
            _STATUS, headers=csrf(client), json={**request, "attempt": started.json()["attempt"]}
        )
        assert linked.json()["status"] == "linked", linked.text
        [result] = (await client.get(_CHANNELS)).json()
        assert result["version"] == platform["version"] + 1
        return dict(result)

    async def save() -> dict[str, Any]:
        result = await client.put(
            path, headers=csrf(client), json={**data, "expected_version": platform["version"]}
        )
        assert result.status_code == 200, result.text
        return dict(result.json())

    platform = await link("ru", _RU_CODE)
    ru = platform["destinations"][1]
    assert ru["language"] == "ru"
    now = utc_now()
    async with database_sessions.begin() as session:
        route = await read_control_route(session, editor, UUID(ru["control_route_id"]))
        approval = await approve_control_route(
            session,
            editor,
            route.id,
            ControlApprovalInput(
                expected_route_token=route.route_token, scheduled_at=now, text="Проверка"
            ),
        )
        attempt = await reserve_control_attempt(session, approval.id, now=now)
        receipt = ControlObservation(
            attempt_id=attempt.request.attempt_id,
            destination_url=attempt.request.destination_url,
            state="published",
            provider_reference="test-post",
        )
        await record_control_observation(
            session,
            approval.id,
            receipt.model_copy(update={"state": "accepted"}) if pending else receipt,
            now=now,
        )

    data = _platform_data("separate")
    platform = await save()
    assert platform["destinations"][1]["control_route_id"] == str(route.id)
    assert platform["destinations"][0]["control_route_id"] is None
    platform = await link("en", _EN_CODE)
    en, ru, _ = platform["destinations"]
    assert en["control_route_id"] and en["qualified_at"] is None
    assert ru["control_route_id"] == str(route.id)
    assert (ru["qualified_at"] is None) == pending

    data["destinations"][2] = {
        "language": "sr-Latn",
        "url": f"https://whatsapp.com/channel/{_SR_CODE}",
    }
    platform = await save()
    platform = await link("sr-Latn", _SR_CODE)
    assert platform["destinations"][:2] == [en, ru]
    assert platform["destinations"][2]["control_route_id"]

    previous = platform
    data["name"] = "Каналы WhatsApp"
    platform = await save()
    assert platform["name"] == data["name"]
    assert platform["version"] == previous["version"] + 1
    assert platform["destinations"] == previous["destinations"]
    assert (await save())["version"] == platform["version"]
    stale = await client.put(
        path, headers=csrf(client), json={**data, "expected_version": previous["version"]}
    )
    assert stale.status_code == 409
    assert (await client.get(_CHANNELS)).json() == [platform]
    async with database_sessions.begin() as session:
        if pending:
            await record_control_observation(session, approval.id, receipt, now=now)
        current = await read_control_route(session, editor, route.id)
        assert current.current and current.qualified_at == now
        assert current.route_token == route.route_token

    data["name"] = "Обновлённые каналы WhatsApp"
    if change == "disable":
        data["destinations"][1]["enabled"] = False
    else:
        data["destinations"][1]["url"] = "https://whatsapp.com/channel/0029VsAnotherNews888888"
    platform = await save()
    assert platform["destinations"][1]["control_route_id"] is None
    data["destinations"][1] = _platform_data("separate")["destinations"][1]
    platform = await save()
    assert platform["destinations"][0]["control_route_id"] == en["control_route_id"]
    new_ru = platform["destinations"][1]
    assert new_ru["control_route_id"] and new_ru["control_route_id"] != str(route.id)
    assert new_ru["qualified_at"] is None


async def test_editor_opens_pairing_in_telegram_form(
    vault_settings: None, migrated_schema: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_USERNAME", _BOT)
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_TOKEN", _TOKEN)
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_WEBHOOK_SECRET", _SECRET)
    monkeypatch.setenv("AELEV_MEDIA_PUBLIC_URL", "https://editor.test")
    monkeypatch.setattr(PrivateMenus, "refresh", AsyncMock())
    monkeypatch.setattr(transport, "available", lambda: True)
    process = FixtureProcess()
    monkeypatch.setattr(transport, "start_pairing", AsyncMock(return_value=process))
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)})
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editor.test") as browser,
    ):
        await create_owner(browser)
        await login(browser, "owner", _OWNER_PASSWORD)
        await _actor(browser, "editor", "editor", _EDITOR)
        platform = await _register(browser, _platform_data("shared"))
        browser.cookies.clear()
        chat = EditorChat(browser)
        card = await chat.press(await chat.type("/platforms"), "WhatsApp Test")
        url = _bot_buttons(card)["Подключить устройство"]["web_app"]["url"]
        assert (
            url
            == f"https://editor.test/telegram/forms/platforms?platform={platform['id']}&access=shared"
        )
        opened = await browser.post(url, json=_launch(_EDITOR))
        assert opened.status_code == 200, opened.text
        headers = {"Authorization": f"Bearer {opened.json()['token']}"}
        data = {"platform_id": platform["id"], "expected_version": platform["version"]}
        started = await browser.post(_START, headers=headers, json=data)
        assert started.status_code == 200, started.text
        qr = await browser.post(
            _STATUS, headers=headers, json={**data, "attempt": started.json()["attempt"]}
        )
        assert qr.status_code == 200 and qr.json()["qr"] == _QR
    assert process.closed.is_set()
