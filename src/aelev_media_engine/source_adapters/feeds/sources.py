import re
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.source_adapters.contracts import SourceAdapterError, SourceBatch
from aelev_media_engine.source_adapters.feeds import nbs
from aelev_media_engine.source_adapters.feeds.source import FEED_CONTENT_TYPES, read_feed
from aelev_media_engine.source_adapters.runtime import (
    SourceAdapter,
    SourceSnapshot,
    SourceTransport,
)
from aelev_media_engine.sources.models import Source
from aelev_media_engine.sources.service import connected_since

_FEED_START = re.compile(rb"\s*(?:<\?xml\s[^>]*\?>\s*)?<(?:rss|feed|rdf:RDF)(?=[\s/>])")


def _matches_page(url: str, body: bytes) -> bool:
    # Признак выбирает проверку XML. Только успешный разбор подтверждает ленту.
    return urlsplit(url).path.lower().endswith((".xml", ".rss", ".atom")) or bool(
        _FEED_START.match(body.removeprefix(b"\xef\xbb\xbf"))
    )


async def _read(
    source: SourceSnapshot, sessions: async_sessionmaker[AsyncSession], transport: SourceTransport
) -> SourceBatch:
    if nbs.find_address(source.url):
        async with sessions() as session:
            since = await session.scalar(
                select(connected_since())
                .select_from(Source)
                .where(Source.id == source.id, Source.policy_version == source.policy_version)
            )
        if since is None:
            raise SourceAdapterError("Настройки источника изменились")
        return await nbs.read_archive(
            transport, str(source.id), since, source.cursor, store=source.may_store
        )
    address = urlsplit(source.url)
    return await read_feed(
        transport.fetch_for(
            "rss",
            str(source.id),
            f"{address.scheme}://{address.netloc}",
            (*FEED_CONTENT_TYPES, "text/html", "application/xhtml+xml"),
        ),
        source.url,
        cursor=source.cursor,
        include_content=source.may_store,
    )


SOURCE_ADAPTER = SourceAdapter(
    key="rss",
    read=_read,
    find_address=nbs.find_address,
    probe_address=nbs.preview,
    cursor_is_content_hash=True,
    content_types=FEED_CONTENT_TYPES,
    probe_content=read_feed,
    matches_page=_matches_page,
    daily_archives=((nbs.ARCHIVE_ID, nbs.TIMEZONE),),
)
