import os
import re

from pydantic import BaseModel, ConfigDict, SecretStr, field_validator

_BOT_USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{4,31}")
_WEBHOOK_SECRET = re.compile(r"[A-Za-z0-9_-]{1,256}")


class EditorialBotSettings(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    bot_username: str | None = None
    webhook_secret: SecretStr | None = None

    @field_validator("bot_username")
    @classmethod
    def validate_bot_username(cls, value: str | None) -> str | None:
        if value is None:
            return None
        username = value.strip().removeprefix("@")
        if not _BOT_USERNAME.fullmatch(username):
            raise ValueError("Укажите имя бота Telegram")
        return username

    @field_validator("webhook_secret")
    @classmethod
    def validate_webhook_secret(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not _WEBHOOK_SECRET.fullmatch(value.get_secret_value()):
            raise ValueError("Секрет вебхука редакции имеет недопустимый формат")
        return value

    @classmethod
    def from_environment(cls) -> "EditorialBotSettings":
        secret = os.environ.get("AELEV_MEDIA_EDITORIAL_BOT_WEBHOOK_SECRET")
        return cls(
            bot_username=os.environ.get("AELEV_MEDIA_EDITORIAL_BOT_USERNAME") or None,
            webhook_secret=SecretStr(secret) if secret else None,
        )
