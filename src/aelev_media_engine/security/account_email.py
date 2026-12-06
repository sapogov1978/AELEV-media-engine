import os
import re
from collections.abc import Collection
from urllib.parse import urlencode

from fastapi import HTTPException
from httpx import AsyncClient, RequestError

from aelev_media_engine.editorial_bot.settings import EditorialBotSettings
from aelev_media_engine.security.models import ROLE_LABELS, Role

_EMAIL = re.compile(
    r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",
    re.ASCII,
)


def normalize_email(value: str) -> str:
    email = value.strip().lower()
    if len(email) > 254 or not _EMAIL.fullmatch(email) or email.index("@") > 64:
        raise ValueError("Укажите корректный email")
    return email


class InvitationMailer:
    def __init__(self, api_key: str, sender: str, origin: str):
        self._api_key = api_key
        self._sender = sender
        self._origin = origin

    @classmethod
    def configured(cls) -> "InvitationMailer":
        api_key = os.environ.get("AELEV_MEDIA_RESEND_API_KEY")
        sender = os.environ.get("AELEV_MEDIA_EMAIL_FROM")
        origin = EditorialBotSettings.from_environment().public_origin
        if not api_key or not sender or not origin:
            raise HTTPException(503, "Отправка приглашений на email ещё не настроена")
        return cls(api_key, sender, origin)

    async def send(self, *, email: str, login: str, roles: Collection[Role], code: str) -> bool:
        # The fragment stays in the browser. It is excluded from HTTP requests and access logs.
        fragment = urlencode({"login": login, "code": code})
        url = f"{self._origin}/api/v1/auth/password-setup#{fragment}"
        role_names = ", ".join(ROLE_LABELS[role] for role in sorted(roles))
        message = (
            f"Вас пригласили в веб-панель AELEV Media Engine.\n"
            f"Логин: {login}\n"
            f"Назначенные роли: {role_names}\n\n"
            f"Установите пароль по ссылке. Она действует 24 часа.\n{url}"
        )
        try:
            async with AsyncClient(timeout=8, trust_env=False) as client:
                response = await client.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json={
                        "from": self._sender,
                        "to": [email],
                        "subject": "Доступ к веб-панели AELEV Media Engine",
                        "text": message,
                    },
                )
        except RequestError:
            return False
        return response.is_success
