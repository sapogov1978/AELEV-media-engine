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
    data = {
        "login": "WorkspaceEditor",
        "password": _AUTHOR_PASSWORD,
        "email": "EDITOR@example.org",
        "roles": ["editor"],
    }
    api = f"{_AUTH}/actors/invitations"
    assert (await client.post(api, json=data)).status_code == 401
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    created = await client.post(api, headers=csrf(client), json=data)
    assert created.status_code == 201, created.text
    assert created.json()["email_accepted"] is False
    assert created.json()["actor"]["login"] == "workspaceeditor"
    assert created.json()["actor"]["password_pending"] is False
    assert _AUTHOR_PASSWORD not in created.text
    actor_id = created.json()["actor"]["actor_id"]
    sent = await client.post(f"{_AUTH}/actors/{actor_id}/email-invitation", headers=csrf(client))
    assert sent.status_code == 200 and sent.json()["email_accepted"] is True
    assert len(mail) == 2
    for message in mail:
        assert "Редактор" in message and "workspaceeditor" in message
        assert "https://editor.test/manage/login" in message
        assert _AUTHOR_PASSWORD not in message and "password-setup" not in message

    await login(client, "workspaceeditor", _AUTHOR_PASSWORD)
    unauthorized = await client.post(
        api,
        headers=csrf(client),
        json=data | {"login": "another-editor", "email": "other@example.org"},
    )
    assert unauthorized.status_code == 403 and len(mail) == 2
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
        "telegram_username": None,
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

    async def username(_token: SecretStr, user_id: int) -> str:
        assert user_id == _EDITOR
        return "NEWUSER"

    monkeypatch.setattr(linking, "send_private_notice", notice)
    monkeypatch.setattr(linking, "read_private_chat_username", username)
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
            "login": "telegram-editor",
            "password": _AUTHOR_PASSWORD,
            "telegram_username": "@NewUser",
            "roles": ["administrator"],
        }
        assigned = await browser.post(
            f"{_AUTH}/actors/invitations", headers=csrf(browser), json=payload
        )
        assert assigned.status_code == 201, assigned.text
        assert assigned.json()["telegram_accepted"] is True
        assert assigned.json()["email_accepted"] is None
        assert assigned.json()["actor"]["login"] == "telegram-editor"
        assert assigned.json()["actor"]["telegram_username"] == "newuser"
        assert assigned.json()["actor"]["telegram_user_id"] == _EDITOR
        assert assigned.json()["actor"]["password_pending"] is False
        assert (await browser.get(path)).json() == []
        assert len(notices) == 1 and notices[0][0] == _EDITOR
        assert "Назначенные роли: Администратор." in str(notices[0][1]["text"])
        assert "telegram-editor" in str(notices[0][1]["text"])
        assert _AUTHOR_PASSWORD not in str(notices[0][1]["text"])
        duplicate = await browser.post(
            f"{_AUTH}/actors/invitations",
            headers=csrf(browser),
            json=payload | {"login": "duplicate"},
        )
        assert duplicate.status_code == 409
        assert len(notices) == 1
        await login(browser, "telegram-editor", _AUTHOR_PASSWORD)


async def test_both_contacts_and_first_telegram_invitation(
    editorial_bot_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = editorial_bot_client
    monkeypatch.delenv("AELEV_MEDIA_SMTP_HOST", raising=False)
    await create_owner(browser)
    await login(browser, "owner", _OWNER_PASSWORD)
    api = f"{_AUTH}/actors/invitations"
    payload = {
        "login": "invited-editor",
        "password": _AUTHOR_PASSWORD,
        "email": "editor@example.org",
        "telegram_username": "@MyEditor",
        "roles": ["editor"],
    }
    for excluded in ({"login"}, {"password"}, {"email", "telegram_username"}):
        invalid = {key: value for key, value in payload.items() if key not in excluded}
        missing = await browser.post(api, headers=csrf(browser), json=invalid)
        assert missing.status_code == 422
    assigned = await browser.post(
        api,
        headers=csrf(browser),
        json=payload,
    )
    assert assigned.status_code == 201, assigned.text
    result = assigned.json()
    assert result["actor"]["email"] == "editor@example.org"
    assert result["actor"]["telegram_username"] == "myeditor"
    assert result["actor"]["telegram_user_id"] is None
    assert result["email_error"] and result["telegram_accepted"] is None
    code = parse_qs(urlsplit(result["telegram"]["url"]).query)["start"][0]
    for event, username in ((20, "another"), (21, "MYEditor")):
        reply = await browser.post(
            _WEBHOOK,
            headers=_TELEGRAM,
            json={
                "update_id": event,
                "message": {
                    "from": {"id": _EDITOR, "is_bot": False, "username": username},
                    "chat": {"id": _EDITOR, "type": "private"},
                    "text": f"/start {code}",
                },
            },
        )
        assert reply.status_code == 200
        if event == 20:
            assert "для которого выдано приглашение" in reply.json()["text"]
        else:
            assert "Назначенные роли: Редактор." in reply.json()["text"]
    users = (await browser.get(f"{_AUTH}/actors")).json()
    assert any(
        actor["telegram_user_id"] == _EDITOR and actor["email"] == "editor@example.org"
        for actor in users
    )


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
