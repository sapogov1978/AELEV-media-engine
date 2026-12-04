import re

TELEGRAM_PUBLIC_ORIGIN = "https://t.me"
CHANNEL_USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}\Z")


def canonical_telegram_channel_url(url: str) -> str | None:
    prefix = f"{TELEGRAM_PUBLIC_ORIGIN}/"
    username = url.removeprefix(prefix)
    if username == url or not CHANNEL_USERNAME.fullmatch(username):
        return None
    return prefix + username.lower()
