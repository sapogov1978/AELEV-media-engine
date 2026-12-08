import re
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, SecretStr, field_validator

from aelev_media_engine.runtime_environment import runtime_environment

_BOT_USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{4,31}")
_WEBHOOK_SECRET = re.compile(r"[A-Za-z0-9_-]{1,256}")


class EditorialBotSettings(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    bot_username: str | None = None
    webhook_secret: SecretStr | None = None
    public_origin: str | None = None

    @field_validator("bot_username")
    @classmethod
    def validate_bot_username(cls, value: str | None) -> str | None:
        if value is None:
            return None
        username = value.strip().removeprefix("@")
        if not _BOT_USERNAME.fullmatch(username):
            raise ValueError("Укажите имя бота Telegram")
        return username

    @field_validator("public_origin")
    @classmethod
    def validate_public_origin(cls, value: str | None) -> str | None:
        if value is None:
            return None
        url = urlsplit(value)
        port = url.port
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.path not in ("", "/")
            or url.query
            or url.fragment
            or port == 0
            or any(
                character.isspace() or ord(character) < 32 or ord(character) == 127
                for character in value
            )
            or "\\" in value
        ):
            raise ValueError("Укажите HTTPS-адрес сервиса без пути")
        return f"https://{url.netloc}"

    @field_validator("webhook_secret")
    @classmethod
    def validate_webhook_secret(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not _WEBHOOK_SECRET.fullmatch(value.get_secret_value()):
            raise ValueError("Секрет вебхука редакции имеет недопустимый формат")
        return value

    @classmethod
    def from_environment(cls) -> "EditorialBotSettings":
        secret = runtime_environment().get("AELEV_MEDIA_EDITORIAL_BOT_WEBHOOK_SECRET")
        return cls(
            bot_username=runtime_environment().get("AELEV_MEDIA_EDITORIAL_BOT_USERNAME") or None,
            webhook_secret=SecretStr(secret) if secret else None,
            public_origin=runtime_environment().get("AELEV_MEDIA_PUBLIC_URL")
            or runtime_environment().get("RENDER_EXTERNAL_URL")
            or None,
        )
