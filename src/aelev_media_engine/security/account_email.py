import asyncio
import re
import smtplib
import ssl
from collections.abc import Collection, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from fastapi import HTTPException
from pydantic import SecretStr

from aelev_media_engine.editorial_bot.settings import EditorialBotSettings
from aelev_media_engine.runtime_environment import runtime_environment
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


@dataclass(frozen=True, slots=True)
class InvitationMailer:
    host: str
    port: int
    implicit_tls: bool
    sender: str
    origin: str
    username: str | None
    password: SecretStr | None

    @classmethod
    def configured(cls) -> "InvitationMailer":
        host = runtime_environment().get("AELEV_MEDIA_SMTP_HOST", "").strip()
        sender = runtime_environment().get("AELEV_MEDIA_EMAIL_FROM", "").strip()
        origin = EditorialBotSettings.from_environment().public_origin
        if not host or not sender or not origin:
            raise HTTPException(503, "Настройте SMTP, адрес отправителя и публичный URL сервиса")
        security = (
            (runtime_environment().get("AELEV_MEDIA_SMTP_SECURITY") or "starttls").strip().lower()
        )
        username = runtime_environment().get("AELEV_MEDIA_SMTP_USERNAME") or None
        password = runtime_environment().get("AELEV_MEDIA_SMTP_PASSWORD") or None
        try:
            port = int(
                runtime_environment().get("AELEV_MEDIA_SMTP_PORT")
                or ("465" if security == "tls" else "587")
            )
            normalize_email(sender)
        except ValueError:
            raise HTTPException(503, "Проверьте порт SMTP и адрес отправителя") from None
        if security not in {"starttls", "tls"} or not 1 <= port <= 65535:
            raise HTTPException(503, "Проверьте порт SMTP и режим шифрования")
        if bool(username) != bool(password):
            raise HTTPException(503, "Укажите имя пользователя и пароль SMTP вместе")
        return cls(
            host=host,
            port=port,
            implicit_tls=security == "tls",
            sender=sender,
            origin=origin,
            username=username,
            password=SecretStr(password) if password else None,
        )

    async def send(self, *, email: str, login: str, roles: Collection[Role]) -> bool:
        role_names = ", ".join(ROLE_LABELS[role] for role in sorted(roles))
        message = EmailMessage()
        message["From"] = Address("AELEV Media Engine", addr_spec=self.sender)
        message["To"] = Address(addr_spec=email)
        message["Subject"] = "Доступ к веб-панели AELEV Media Engine"
        message["Date"] = formatdate()
        message["Message-ID"] = make_msgid(domain=self.sender.split("@", 1)[1])
        message.set_content(
            f"Администратор создал для вас учётную запись AELEV Media Engine.\n"
            f"Логин: {login}\n"
            f"Назначенные роли: {role_names}\n\n"
            f"Войдите с паролем от администратора.\n{self.origin}/manage/login",
            cte="quoted-printable",
        )
        try:
            return await asyncio.to_thread(self._send_smtp, message, email)
        except OSError:
            return False

    def _send_smtp(self, message: EmailMessage, recipient: str) -> bool:
        with self._connection() as client:
            return not client.send_message(message, from_addr=self.sender, to_addrs=[recipient])

    async def check_connection(self) -> None:
        await asyncio.to_thread(self._check_smtp)

    def _check_smtp(self) -> None:
        with self._connection():
            pass

    @contextmanager
    def _connection(self) -> Iterator[smtplib.SMTP]:
        context = ssl.create_default_context()
        client = (
            smtplib.SMTP_SSL(self.host, self.port, timeout=8, context=context)
            if self.implicit_tls
            else smtplib.SMTP(self.host, self.port, timeout=8)
        )
        try:
            if not self.implicit_tls:
                client.starttls(context=context)
            if self.username is not None and self.password is not None:
                client.login(self.username, self.password.get_secret_value())
            yield client
        finally:
            # A lost QUIT response does not change a server's acceptance of DATA.
            with suppress(OSError):
                client.quit()
            client.close()
