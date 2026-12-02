import re
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

from aelev_media_engine.source_adapters.contracts import (
    SourceAdapterError,
    SourceRecord,
    json_value,
    object_value,
    text_value,
)

_CHANNEL_ID = re.compile(r"-100(?P<internal>[1-9]\d*)\Z")
_USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}\Z")
_UPDATE_KINDS = ("channel_post", "edited_channel_post")


@dataclass(frozen=True, slots=True)
class TelegramBotChannel:
    chat_id: int
    username: str | None = None

    def __post_init__(self) -> None:
        if not _CHANNEL_ID.fullmatch(str(self.chat_id)) or abs(self.chat_id) >= 2**52:
            raise SourceAdapterError("Ожидается числовой ID Telegram-канала")
        if self.username is not None and not _USERNAME.fullmatch(self.username):
            raise SourceAdapterError("Некорректное публичное имя Telegram-канала")


def telegram_channel_address(url: str) -> str | None:
    address = urlsplit(url)
    if address.hostname not in {"t.me", "telegram.me"}:
        return None
    username, *rest = address.path.strip("/").removeprefix("s/").split("/")
    if not _USERNAME.fullmatch(username) or (
        rest and (len(rest) != 1 or not rest[0].isascii() or not rest[0].isdecimal())
    ):
        raise SourceAdapterError("Укажите публичную ссылку на Telegram-канал вида https://t.me/имя")
    return username.lower()


def telegram_channel(payload: bytes) -> TelegramBotChannel | None:
    update = object_value(json_value(payload))
    message = _channel_message(update)
    if message is None:
        return None
    chat = object_value(message.get("chat"))
    if chat.get("type") != "channel":
        return None
    chat_id = chat.get("id")
    if type(chat_id) is not int:
        return None
    name = chat.get("username")
    username = name if isinstance(name, str) and _USERNAME.fullmatch(name) else None
    return TelegramBotChannel(chat_id, username)


def telegram_channel_id(payload: bytes) -> int | None:
    channel = telegram_channel(payload)
    return channel.chat_id if channel is not None else None


def normalize_telegram_update(
    payload: bytes, channel: TelegramBotChannel, *, include_content: bool = False
) -> SourceRecord | None:
    """Нормализовать обновление после проверки входящего секрета SEC-02."""
    update = object_value(json_value(payload))
    message = _channel_message(update)
    if message is None:
        return None
    chat = object_value(message.get("chat"))
    if chat.get("type") != "channel" or chat.get("id") != channel.chat_id:
        return None

    message_id = _positive_int(message.get("message_id"))
    update_id = _positive_int(update.get("update_id"))
    original_time = _positive_int(message.get("date"))
    if "edited_channel_post" in update:
        changed_time = _positive_int(message.get("edit_date"))
        if changed_time < original_time:
            raise SourceAdapterError("Дата правки Telegram предшествует исходному сообщению")
    else:
        changed_time = original_time
    try:
        published_at = datetime.fromtimestamp(original_time, UTC)
    except (OverflowError, OSError, ValueError) as error:
        raise SourceAdapterError("Некорректная дата исходного сообщения Telegram") from error

    username = chat.get("username")
    if not isinstance(username, str) or not _USERNAME.fullmatch(username):
        username = None
    if username and channel.username and username.casefold() != channel.username.casefold():
        username = None
    channel_path = username or f"c/{str(channel.chat_id)[4:]}"
    return SourceRecord(
        external_id=f"{channel.chat_id}:{message_id}",
        revision=f"{changed_time}:{update_id}",
        url=f"https://t.me/{channel_path}/{message_id}",
        published_at=published_at,
        title=text_value(chat.get("title"), max_length=300),
        text=(
            text_value(message.get("text"), max_length=100_000)
            or text_value(message.get("caption"), max_length=100_000)
        )
        if include_content
        else None,
    )


def _channel_message(update: dict[str, object]) -> dict[str, object] | None:
    kinds = [kind for kind in _UPDATE_KINDS if kind in update]
    if not kinds:
        return None
    if len(kinds) != 1:
        raise SourceAdapterError("Обновление Telegram содержит несколько типов сообщений")
    return object_value(update[kinds[0]])


def _positive_int(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 < value < 2**63:
        raise SourceAdapterError("Некорректные числовые метаданные Telegram")
    return value
