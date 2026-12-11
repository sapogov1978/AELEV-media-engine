import re
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import UUID

from aelev_media_engine.security.credentials import CredentialScope

WHATSAPP_ADAPTER_KEY = "whatsapp"
_ORIGIN = "https://whatsapp.com"
_CHANNEL_PATH = re.compile(r"/channel/([A-Za-z0-9_-]{12,128})/?")
_UPDATE_PATH = re.compile(r"/channel/([A-Za-z0-9_-]{12,128})/([1-9][0-9]{0,19})/?")
_CHANNEL_ID = re.compile(r"[1-9][0-9]{0,31}@newsletter")
_INVALID_URL = re.compile(r"[\x00-\x20\x7f]")


def _whatsapp_path(value: str) -> str | None:
    if _INVALID_URL.search(value):
        return None
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if url.scheme != "https" or url.netloc.lower() not in {"whatsapp.com", "www.whatsapp.com"}:
        return None
    return url.path


def channel_code(value: str) -> str:
    path = _whatsapp_path(value)
    match = _CHANNEL_PATH.fullmatch(path) if path is not None else None
    if match is None:
        raise ValueError("Укажите ссылку на канал WhatsApp")
    return match[1]


def canonical_channel_url(value: str) -> str:
    return f"{_ORIGIN}/channel/{channel_code(value)}"


def channel_update(value: str) -> tuple[str, str] | None:
    path = _whatsapp_path(value)
    match = _UPDATE_PATH.fullmatch(path) if path is not None else None
    return (match[1], match[2]) if match is not None else None


@dataclass(frozen=True, slots=True)
class WhatsAppAccount:
    credential_id: UUID
    channel_url: str
    channel_id: str

    def __post_init__(self) -> None:
        if self.channel_url != canonical_channel_url(self.channel_url):
            raise ValueError("Проверьте ссылку на канал WhatsApp")
        if _CHANNEL_ID.fullmatch(self.channel_id) is None:
            raise ValueError("Проверьте идентификатор канала WhatsApp")

    @property
    def code(self) -> str:
        return channel_code(self.channel_url)

    @property
    def scope(self) -> CredentialScope:
        return CredentialScope.for_hashed_account(
            WHATSAPP_ADAPTER_KEY, f"{self.channel_url}/{self.channel_id}", "publish"
        )
