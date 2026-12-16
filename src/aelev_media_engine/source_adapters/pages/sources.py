from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.source_adapters.contracts import Fetch, SourceBatch
from aelev_media_engine.source_adapters.pages.source import PAGE_CONTENT_TYPES, read_web_page
from aelev_media_engine.source_adapters.pages.source_photo import (
    accepts_photo_address,
    read_original_photo,
)
from aelev_media_engine.source_adapters.runtime import (
    OriginalPhotoReader,
    SourceAdapter,
    SourceSnapshot,
    SourceTransport,
)


async def _read(
    source: SourceSnapshot, _sessions: async_sessionmaker[AsyncSession], transport: SourceTransport
) -> SourceBatch:
    address = urlsplit(source.url)
    return await read_web_page(
        transport.fetch_for(
            "web", str(source.id), f"{address.scheme}://{address.netloc}", PAGE_CONTENT_TYPES
        ),
        source.url,
        cursor=source.cursor,
        include_content=source.may_store,
    )


async def _read_evidence(fetch: Fetch, url: str) -> SourceBatch:
    return await read_web_page(fetch, url, include_content=True)


SOURCE_ADAPTER = SourceAdapter(
    key="web",
    original_photo=OriginalPhotoReader(accepts_photo_address, read_original_photo),
    read=_read,
    cursor_is_content_hash=True,
    content_types=PAGE_CONTENT_TYPES,
    probe_content=read_web_page,
    read_evidence=_read_evidence,
)
