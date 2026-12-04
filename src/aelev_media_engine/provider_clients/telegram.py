import re
from urllib.parse import urlsplit

from aelev_media_engine.source_adapters.contracts import SourceAdapterError

TELEGRAM_PUBLIC_ORIGIN = "https://t.me"
CHANNEL_USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}\Z")


def canonical_telegram_channel_url(url: str) -> str | None:
    prefix = f"{TELEGRAM_PUBLIC_ORIGIN}/"
    username = url.removeprefix(prefix)
    if username == url or not CHANNEL_USERNAME.fullmatch(username):
        return None
    return prefix + username.lower()


def telegram_channel_address(url: str) -> str | None:
    address = urlsplit(url)
    if address.hostname not in {"t.me", "telegram.me"}:
        return None
    username, *rest = address.path.strip("/").removeprefix("s/").split("/")
    if not CHANNEL_USERNAME.fullmatch(username) or (
        rest and (len(rest) != 1 or not rest[0].isascii() or not rest[0].isdecimal())
    ):
        raise SourceAdapterError("Укажите публичную ссылку на Telegram-канал вида https://t.me/имя")
    return username.lower()
