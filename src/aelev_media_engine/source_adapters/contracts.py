import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Protocol
from urllib.parse import urlsplit


class SourceAdapterError(ValueError):
    """Ошибка входного поставщика без сохранения чувствительного ответа."""


class SourceUnavailable(SourceAdapterError):
    """Источник снят с публикации, удалён или доступ к нему отозван."""


class FeedFormatError(SourceAdapterError):
    def __init__(self, *, html: bool = False, position: tuple[int, int] | None = None) -> None:
        self.html = html
        detail = "Сайт вернул HTML вместо ленты RSS или Atom" if html else "Ошибка XML в ленте"
        if position:
            detail += f". Строка {position[0]}, столбец {position[1] + 1}"
        super().__init__(detail)


class SourceRateLimited(SourceAdapterError):
    def __init__(self, retry_at: datetime | None = None) -> None:
        super().__init__("Поставщик ограничил частоту запросов")
        self.retry_at = retry_at


@dataclass(frozen=True, slots=True)
class SourceRecord:
    external_id: str
    revision: str
    url: str
    published_at: datetime | None = None
    title: str | None = None
    text: str | None = None
    deleted: bool = False
    telegram_protected_content: bool | None = None

    def as_event(self) -> dict[str, object]:
        event = asdict(self)
        if self.telegram_protected_content is None:
            del event["telegram_protected_content"]
        return event


@dataclass(frozen=True, slots=True)
class SourcePreview:
    title: str | None = None
    description: str | None = None
    latest_post_url: str | None = None
    latest_post_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SourceBatch:
    records: tuple[SourceRecord, ...]
    next_cursor: str | None
    advance_cursor: bool = False
    initial_complete: bool = False
    preview: SourcePreview | None = None


@dataclass(frozen=True, slots=True)
class AdapterResponse:
    status_code: int
    headers: Mapping[str, str]
    body: bytes
    url: str

    def header(self, name: str) -> str | None:
        return next((value for key, value in self.headers.items() if key.lower() == name), None)


class Fetch(Protocol):
    async def __call__(
        self, url: str, *, headers: Mapping[str, str], max_bytes: int
    ) -> AdapterResponse:
        """Получить ограниченный ответ через проверенный внешний транспорт."""
        ...


def json_value(body: bytes) -> object:
    try:
        return json.loads(body)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise SourceAdapterError("Поставщик вернул некорректный JSON") from error


def object_value(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise SourceAdapterError("Поставщик вернул объект неожиданного формата")
    return value


def text_value(value: object, *, max_length: int) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.replace("\x00", "").encode("utf-8", errors="replace").decode().strip()
    return stripped[:max_length] or None


def https_url(value: str) -> str:
    if any(ord(character) < 33 or ord(character) == 127 for character in value):
        raise SourceAdapterError("Ссылка источника содержит недопустимые символы")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as error:
        raise SourceAdapterError("Некорректная ссылка источника") from error
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or port not in (None, 443)
        or len(value) > 2048
    ):
        raise SourceAdapterError("Ожидается HTTPS-ссылка источника")
    return value


def revision_digest(*fields: str | None) -> str:
    encoded = json.dumps(fields, ensure_ascii=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def checked_body(response: AdapterResponse, *, max_bytes: int) -> bytes:
    if response.status_code == 429:
        raise SourceRateLimited()
    if response.status_code in (401, 403, 404, 410, 451):
        raise SourceUnavailable("Публичный источник недоступен")
    if response.status_code != 200 or len(response.body) > max_bytes:
        raise SourceAdapterError("Не удалось прочитать ограниченный ответ источника")
    return response.body
