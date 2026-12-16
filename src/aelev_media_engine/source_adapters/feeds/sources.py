from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.source_adapters.contracts import SourceBatch
from aelev_media_engine.source_adapters.feeds.source import FEED_CONTENT_TYPES, read_feed
from aelev_media_engine.source_adapters.runtime import (
    SourceAdapter,
    SourceSnapshot,
    SourceTransport,
)


async def _read(
    source: SourceSnapshot, _sessions: async_sessionmaker[AsyncSession], transport: SourceTransport
) -> SourceBatch:
    address = urlsplit(source.url)
    return await read_feed(
        transport.fetch_for(
            "rss", str(source.id), f"{address.scheme}://{address.netloc}", FEED_CONTENT_TYPES
        ),
        source.url,
        cursor=source.cursor,
        include_content=source.may_store,
    )


SOURCE_ADAPTER = SourceAdapter(
    key="rss",
    read=_read,
    cursor_is_content_hash=True,
    content_types=FEED_CONTENT_TYPES,
    probe_content=read_feed,
)
