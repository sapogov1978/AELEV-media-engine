import smtplib
from email.message import EmailMessage
from ssl import CERT_REQUIRED, SSLContext
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import JsonValue, SecretStr
from test_editorial_bot_ingress import _EDITOR, _SECRET, _TELEGRAM, _WEBHOOK, _actor, _message
from test_editorial_bot_ingress import editorial_bot_client as editorial_bot_client
from test_security_api import (
    _AUTHOR_PASSWORD,
    _BOOTSTRAP_TOKEN,
    _OWNER_PASSWORD,
    create_owner,
    csrf,
    login,
)
from test_security_api import client as client
from test_security_api import web_app as web_app

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial_bot import linking

pytestmark = pytest.mark.postgres
_AUTH = "/api/v1/auth"


async def test_email_invitation_retry_and_personal_profile(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AELEV_MEDIA_SMTP_HOST", "smtp.example.org")
    monkeypatch.setenv("AELEV_MEDIA_SMTP_PORT", "2525")
    monkeypatch.setenv("AELEV_MEDIA_SMTP_SECURITY", "starttls")
    monkeypatch.setenv("AELEV_MEDIA_SMTP_USERNAME", "editorial")
    monkeypatch.setenv("AELEV_MEDIA_SMTP_PASSWORD", "local-smtp-test-password")
    monkeypatch.setenv("AELEV_MEDIA_EMAIL_FROM", "editorial@example.org")
    monkeypatch.setenv("AELEV_MEDIA_PUBLIC_URL", "https://editor.test")
    mail: list[str] = []

    class TestSMTP:
        def __init__(self, host: str, port: int, *, timeout: float):
            assert (host, port, timeout) == ("smtp.example.org", 2525, 8)
            self.secure = False
            self.authenticated = False

        def starttls(self, *, context: SSLContext) -> None:
            assert context.check_hostname and context.verify_mode == CERT_REQUIRED
            self.secure = True

        def login(self, user: str, password: str) -> None:
            assert self.secure and (user, password) == ("editorial", "local-smtp-test-password")
            self.authenticated = True

        def send_message(
            self, message: EmailMessage, *, from_addr: str, to_addrs: list[str]
        ) -> dict[str, tuple[int, bytes]]:
            assert self.authenticated
            assert from_addr == "editorial@example.org" and to_addrs == ["editor@example.org"]
            assert str(message["To"]) == "editor@example.org"
            body = message.get_content()
            assert isinstance(body, str)
            mail.append(body)
            if len(mail) == 1:
                raise smtplib.SMTPDataError(451, b"temporary failure")
            return {}

        def quit(self) -> None:
            raise smtplib.SMTPServerDisconnected

        def close(self) -> None:
            pass

    monkeypatch.setattr(smtplib, "SMTP", TestSMTP)
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    created = await client.post(
        f"{_AUTH}/actors/invitations",
        headers=csrf(client),
        json={
            "login": "WorkspaceUser",
            "email": "EDITOR@example.org",
            "roles": ["editor"],
            "channel": "email",
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["email_accepted"] is False
    actor_id = created.json()["actor"]["actor_id"]
    sent = await client.post(f"{_AUTH}/actors/{actor_id}/email-invitation", headers=csrf(client))
    assert sent.status_code == 200 and sent.json()["email_accepted"] is True
    assert all("Редактор" in message for message in mail)
    previous, current = (
        parse_qs(urlsplit(message.splitlines()[-1]).fragment)["code"][0] for message in mail
    )
    assert previous != current and current not in sent.text
    form = await client.get(f"{_AUTH}/password-setup")
    assert "/manage/assets/password-setup.js" in form.text
    setup = {"login": "workspaceuser", "password": _AUTHOR_PASSWORD, "setup_code": current}
    rejected = await client.post(f"{_AUTH}/password-setup", json=setup | {"setup_code": previous})
    assert rejected.status_code == 401
    assert (await client.post(f"{_AUTH}/password-setup", data=setup)).status_code == 200
    assert (await client.post(f"{_AUTH}/password-setup", json=setup)).status_code == 401
    assert (
        await client.post(f"{_AUTH}/actors/{actor_id}/email-invitation", headers=csrf(client))
    ).status_code == 409

    await login(client, "workspaceuser", _AUTHOR_PASSWORD)
    page = await client.get("/manage/profile")
    assert page.status_code == 200 and "Личный кабинет" in page.text
    assert (await client.get(f"{_AUTH}/profile")).json()["email"] == "editor@example.org"
    profile = {
        "login": "renamed",
        "email": "new@example.org",
        "current_password": _AUTHOR_PASSWORD,
    }
    assert (await client.patch(f"{_AUTH}/profile", json=profile)).status_code == 403
    assert (
        await client.patch(
            f"{_AUTH}/profile", headers=csrf(client), json=profile | {"roles": ["administrator"]}
        )
    ).status_code == 422
    changed = await client.patch(f"{_AUTH}/profile", headers=csrf(client), json=profile)
    assert changed.status_code == 200
    assert changed.json() == {
        "login": "renamed",
        "email": "new@example.org",
        "roles": ["editor"],
        "telegram_user_id": None,
    }
    new_password = "new-only-a-test-password"
    changed = await client.patch(
        f"{_AUTH}/profile",
        headers=csrf(client),
        json={"current_password": _AUTHOR_PASSWORD, "new_password": new_password},
    )
    assert changed.status_code == 200
    assert (await client.get(f"{_AUTH}/profile")).status_code == 401
    await login(client, "renamed", new_password)


async def test_telegram_access_request_binds_and_notifies_without_manual_id(
    migrated_schema: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_USERNAME", "TestEditorialBot")
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_WEBHOOK_SECRET", _SECRET)
    monkeypatch.setenv("AELEV_MEDIA_EDITORIAL_BOT_TOKEN", "123456:test-bot-credential-fixture")
    notices = []

    async def notice(_token: SecretStr, user_id: int, answer: dict[str, JsonValue]) -> None:
        notices.append((user_id, answer))

    async def acknowledge(_token: SecretStr, _callback_id: str) -> None:
        return None

    monkeypatch.setattr(linking, "send_private_notice", notice)
    monkeypatch.setattr(
        "aelev_media_engine.editorial_bot.ingress.acknowledge_callback", acknowledge
    )
    app = create_app(
        migrated_schema.model_copy(
            update={
                "bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN),
            }
        )
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://editor.test"
    ) as browser:
        update = {
            "update_id": 19,
            "callback_query": {
                "id": "request-19",
                "data": linking.ACCESS_REQUEST_CALLBACK,
                "from": {
                    "id": _EDITOR,
                    "is_bot": False,
                    "first_name": "New user",
                    "username": "newuser",
                },
                "message": {"chat": {"id": _EDITOR, "type": "private"}},
            },
        }
        received = await browser.post(_WEBHOOK, headers=_TELEGRAM, json=update)
        assert received.status_code == 200 and "Запрос доступа отправлен" in received.json()["text"]
        path = "/api/v1/telegram/access-requests"
        assert (await browser.get(path)).status_code == 401
        await create_owner(browser)
        await login(browser, "owner", _OWNER_PASSWORD)
        requests = (await browser.get(path)).json()
        assert len(requests) == 1 and requests[0]["username"] == "newuser"
        assert "telegram_user_id" not in requests[0]
        payload = {
            "login": "direct",
            "channel": "telegram",
            "telegram_request_id": requests[0]["id"],
            "roles": ["administrator"],
        }
        assigned = await browser.post(
            f"{_AUTH}/actors/invitations", headers=csrf(browser), json=payload
        )
        assert assigned.status_code == 201, assigned.text
        assert assigned.json()["telegram_accepted"] is True
        assert assigned.json()["actor"]["telegram_user_id"] == _EDITOR
        assert assigned.json()["actor"]["password_pending"] is True
        assert (await browser.get(path)).json() == []
        assert len(notices) == 1 and notices[0][0] == _EDITOR
        assert "Назначенные роли: Администратор." in str(notices[0][1]["text"])
        duplicate = await browser.post(
            f"{_AUTH}/actors/invitations",
            headers=csrf(browser),
            json=payload | {"login": "duplicate"},
        )
        assert duplicate.status_code == 409
        assert len(notices) == 1


async def test_user_can_connect_and_disconnect_telegram_from_profile(
    editorial_bot_client: AsyncClient,
) -> None:
    browser = editorial_bot_client
    await create_owner(browser)
    await login(browser, "owner", _OWNER_PASSWORD)
    await _actor(browser, "self-linking", "editor")
    await login(browser, "self-linking", _AUTHOR_PASSWORD)
    endpoint = "/api/v1/telegram/profile"
    invitation = await browser.post(f"{endpoint}/invitation", headers=csrf(browser))
    assert invitation.status_code == 201, invitation.text
    token = parse_qs(urlsplit(invitation.json()["url"]).query)["start"][0]
    connected = await browser.post(
        _WEBHOOK, headers=_TELEGRAM, json=_message(20, text=f"/start {token}")
    )
    assert (
        connected.status_code == 200 and "Назначенные роли: Редактор." in connected.json()["text"]
    )
    assert (await browser.get(f"{_AUTH}/profile")).json()["telegram_user_id"] == str(_EDITOR)
    assert (await browser.delete(endpoint)).status_code == 403
    assert (await browser.delete(endpoint, headers=csrf(browser))).status_code == 204
    assert (await browser.get(f"{_AUTH}/profile")).json()["telegram_user_id"] is None
