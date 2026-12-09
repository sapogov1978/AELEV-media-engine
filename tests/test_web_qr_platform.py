import json

import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from test_security_api import _OWNER_PASSWORD, create_owner, login
from test_security_api import client as client
from test_security_api import web_app as web_app
from test_telegram_publication_runtime import vault_settings as vault_settings
from test_web_own_release import _editor_page, pw

from aelev_media_engine.adapters.whatsapp import transport
from aelev_media_engine.security.egress import ExternalResponse

pytestmark = pytest.mark.postgres
_QR = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptV"
    "AAAACklEQVR4nGP4DwABAQEAsTj2FAAAAABJRU5ErkJggg=="
)


@pytest.mark.parametrize("separate", [False, True], ids=["shared", "per-language"])
async def test_editor_pairs_and_selects_a_channel_in_settings(
    client: AsyncClient, vault_settings: None, monkeypatch: pytest.MonkeyPatch, separate: bool
) -> None:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    monkeypatch.setenv("AELEV_MEDIA_WHATSAPP_WEB_URL", "http://whatsapp-web:3000")
    monkeypatch.setenv("AELEV_MEDIA_WHATSAPP_WEB_SECRET", "q" * 40)
    code = "a" * 24
    channel_url = f"https://whatsapp.com/channel/{code}"
    scanned = False
    claims = 0

    def response(data: object) -> ExternalResponse:
        return ExternalResponse(200, "application/json", {}, json.dumps(data).encode(), "test")

    async def session_status(profile: SecretStr) -> ExternalResponse:
        return response({"status": "connected"} if scanned else {"status": "qr", "qr": _QR})

    async def channels(profile: SecretStr, url: str | None = None) -> ExternalResponse:
        return response(
            {"channels": [{"id": code, "url": channel_url, "name": "Журнал", "can_publish": True}]}
        )

    async def claim(profile: SecretStr) -> None:
        nonlocal claims
        assert scanned
        claims += 1

    monkeypatch.setattr(transport, "session_status", session_status)
    monkeypatch.setattr(transport, "channels", channels)
    monkeypatch.setattr(transport, "claim", claim)
    async with _editor_page(client) as page:
        await page.goto(str(client.base_url).rstrip("/") + "/manage/settings/platforms")
        add = page.locator("#add-platform")
        await add.locator("summary").first.click()
        await add.get_by_label("Название площадки").fill("Редакция")
        await add.get_by_role("combobox").select_option("whatsapp")
        if separate:
            await add.get_by_label("Отдельный доступ для каждого языка").check()
        await add.get_by_role("button", name="Добавить", exact=True).click()
        card = page.locator("#records details.card").first
        pairing = card.locator("[data-qr-access]").first
        if separate:
            pairing = (
                card.locator("fieldset.destination")
                .filter(has=page.get_by_text("Английский", exact=True))
                .locator("[data-qr-access]")
            )
            if not await pairing.evaluate("(node) => node.open"):
                await pairing.locator("summary").click()
        await pairing.get_by_role("button", name="Показать QR-код").click()
        await pw.expect(
            pairing.get_by_role("img", name="QR-код для привязки телефона")
        ).to_be_visible()
        assert not await card.locator("input[type=password]").count()
        scanned = True
        await pairing.get_by_label("Английский").select_option(channel_url, timeout=12000)
        await pairing.get_by_role("button", name="Сохранить подключение").click()
        await pw.expect(page.locator("#status")).to_have_text(
            "Номер подключён. Выбранные каналы сохранены."
        )
    [platform] = (await client.get("/api/v1/channels")).json()
    destinations = [item for item in platform["destinations"] if item["enabled"]]
    assert [(d["language"], d["url"]) for d in destinations] == [("en", channel_url)]
    assert destinations[0]["credentials_configured"]
    assert platform["shared_credentials_configured"] == (not separate)
    assert claims == 1
