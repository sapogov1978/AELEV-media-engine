"""Поля установки для дополнительных интеграций."""

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import Field, SecretStr


@dataclass(frozen=True)
class FieldDescription:
    name: str
    title: str
    control: Literal["text", "password", "number", "checkbox", "topics"] = "text"
    hint: str = ""


def field(
    name: str,
    title: str,
    control: Literal["text", "password", "number", "checkbox", "topics"] = "text",
    hint: str = "",
) -> FieldDescription:
    return FieldDescription(f"AELEV_MEDIA_{name}", title, control, hint)


GROUPS = (
    (
        "bot",
        "Бот редакции",
        (
            field("EDITORIAL_BOT_USERNAME", "Имя бота", hint="@имя_бота"),
            field("EDITORIAL_BOT_TOKEN", "Токен бота", "password"),
            field("EDITORIAL_BOT_WEBHOOK_SECRET", "Секрет вебхука", "password"),
            field(
                "EDITORIAL_BOT_DIGEST_AT", "Время подборки в часовом поясе редакции", hint="09:00"
            ),
            field("EDITORIAL_BOT_URGENT_TOPICS", "Срочные темы, по одной в строке", "topics"),
        ),
    ),
    (
        "mail",
        "Почта",
        (
            field("SMTP_HOST", "Сервер SMTP", hint="smtp.example.org"),
            field("SMTP_PORT", "Порт SMTP", "number", "587"),
            field("SMTP_SECURITY", "Шифрование SMTP", hint="starttls или tls"),
            field("EMAIL_FROM", "Адрес отправителя"),
            field("SMTP_USERNAME", "Логин SMTP"),
            field("SMTP_PASSWORD", "Пароль SMTP", "password"),
        ),
    ),
    (
        "webhooks",
        "Приём вебхуков",
        (
            field("GITHUB_WEBHOOK_SECRET", "Секрет вебхука GitHub", "password"),
            field("TELEGRAM_WEBHOOK_SECRET", "Секрет вебхука каналов Telegram", "password"),
        ),
    ),
)
FIELDS = {item.name: item for _, _, items in GROUPS for item in items}
_RUNTIME_LIMITS = frozenset(
    {
        "AELEV_MEDIA_WEBHOOK_MAX_BYTES",
        "AELEV_MEDIA_TICK_MAX_JOBS",
        "AELEV_MEDIA_TICK_MAX_SECONDS",
    }
)
type Values = Annotated[
    dict[str, Annotated[SecretStr, Field(max_length=4096)] | None], Field(max_length=48)
]


def valid_components(values: Values) -> Values:
    if values.keys() - FIELDS.keys() - _RUNTIME_LIMITS:
        raise ValueError("Неизвестное поле интеграции")
    return values


def stored_components(values: Values) -> Values:
    previous = {
        "AELEV_MEDIA_BACKUP_ENABLED",
        "AELEV_MEDIA_BACKUP_DATABASE_URL",
        "AELEV_MEDIA_BACKUP_SCHEMA",
        "AELEV_MEDIA_BACKUP_TIMEOUT_SECONDS",
        "AELEV_MEDIA_BACKUP_KEY_B64",
        "AELEV_MEDIA_BACKUP_S3_ENDPOINT",
        "AELEV_MEDIA_BACKUP_S3_REGION",
        "AELEV_MEDIA_BACKUP_S3_BUCKET",
        "AELEV_MEDIA_BACKUP_S3_ACCESS_KEY",
        "AELEV_MEDIA_BACKUP_S3_SECRET_KEY",
    }
    valid_components({key: value for key, value in values.items() if key not in previous})
    return values


def component_view(values: Values) -> dict[str, dict[str, str | bool]]:
    return {
        key: {"saved": bool(value and value.get_secret_value())}
        if FIELDS[key].control == "password"
        else {"value": value.get_secret_value() if value else ""}
        for key, value in values.items()
        if key in FIELDS
    }
