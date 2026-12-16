import re
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.security.egress import ExternalRequestError
from aelev_media_engine.source_adapters.contracts import (
    SourceAdapterError,
    SourceBatch,
    SourcePreview,
)
from aelev_media_engine.source_adapters.runtime import (
    OriginalPhotoReader,
    SourceAdapter,
    SourceSnapshot,
    SourceTransport,
)
from aelev_media_engine.source_adapters.telegram.address import (
    CHANNEL_USERNAME,
    TELEGRAM_PUBLIC_ORIGIN,
    telegram_channel_address,
)
from aelev_media_engine.source_adapters.telegram.source import TelegramBotChannel
from aelev_media_engine.source_adapters.telegram.source_photo import (
    accepts_photo_address,
    read_original_photo,
)
from aelev_media_engine.source_adapters.telegram.source_preview import (
    read_telegram_preview,
)
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.schemas import SourceAccess, SourceDraft

_MESSAGE_ID = re.compile(r"[1-9][0-9]*")
_WEB_CONTENT_TYPES = ("text/html", "application/xhtml+xml")


def _find_address(address: str) -> SourceDraft | None:
    alias = address.removeprefix("@")
    username = (
        alias.lower() if CHANNEL_USERNAME.fullmatch(alias) else telegram_channel_address(address)
    )
    if username is None:
        return None
    return SourceDraft(
        adapter="telegram",
        external_id=f"@{username}",
        display_name=f"@{username}",
        url=f"https://t.me/{username}",
    )


async def _read_preview(
    transport: SourceTransport, username: str, *, cursor: str | None, include_content: bool = False
) -> SourceBatch:
    return await read_telegram_preview(
        transport.fetch_for("telegram", f"@{username}", TELEGRAM_PUBLIC_ORIGIN, _WEB_CONTENT_TYPES),
        username,
        cursor=cursor,
        include_content=include_content,
    )


async def _read(
    source: SourceSnapshot, _sessions: async_sessionmaker[AsyncSession], transport: SourceTransport
) -> SourceBatch:
    username = telegram_channel_address(source.url)
    if username is None or source.external_id != f"@{username}":
        raise SourceAdapterError("Ожидается подтверждённый адрес предпросмотра Telegram")
    return await _read_preview(
        transport, username, cursor=source.cursor, include_content=source.may_store
    )


async def _probe_address(draft: SourceDraft, transport: SourceTransport) -> bool | SourcePreview:
    try:
        batch = await _read_preview(transport, draft.external_id.removeprefix("@"), cursor=None)
    except (ExternalRequestError, SourceAdapterError):
        return False
    return batch.preview or True


def _requires_signed_binding(external_id: str) -> bool:
    identifier = external_id.removeprefix("-")
    return identifier.isascii() and identifier.isdecimal()


def _accepts_public_preview(source: Source) -> bool:
    return source.external_id.startswith("@") and source.access == SourceAccess.UNVERIFIED


def _can_forward(source: Source, snapshot: dict[str, object], external_id: str, link: str) -> bool:
    if (
        source.adapter != "telegram"
        or source.access not in {SourceAccess.PUBLIC, SourceAccess.AUTHORIZED}
        or snapshot.get("access") not in (SourceAccess.PUBLIC, SourceAccess.AUTHORIZED)
    ):
        return False
    channel_id, separator, message_id = external_id.partition(":")
    if channel_id != source.external_id or not separator or not _MESSAGE_ID.fullmatch(message_id):
        return False
    try:
        channel = TelegramBotChannel(int(channel_id))
        parsed = urlsplit(link)
        username = telegram_channel_address(source.url)
    except (SourceAdapterError, ValueError):
        return False
    if (parsed.scheme, parsed.netloc) != ("https", "t.me") or parsed.query or parsed.fragment:
        return False
    if username is not None and parsed.path.casefold() == f"/{username}/{message_id}":
        return True
    return source.access == SourceAccess.AUTHORIZED and (
        parsed.path == f"/c/{channel.mtproto_id}/{message_id}"
    )


SOURCE_ADAPTER = SourceAdapter(
    key="telegram",
    read=_read,
    poll_id_prefix="@",
    find_address=_find_address,
    probe_address=_probe_address,
    verify_forward=_can_forward,
    binding_required_after_revoke=_requires_signed_binding,
    accepts_public_probe=_accepts_public_preview,
    unverified_message="Проверьте адрес канала или дождитесь события от подключённого бота",
    original_photo=OriginalPhotoReader(accepts_photo_address, read_original_photo),
)
