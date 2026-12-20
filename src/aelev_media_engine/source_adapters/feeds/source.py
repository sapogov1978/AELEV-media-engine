import hashlib
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin
from xml.etree import ElementTree as ET

from aelev_media_engine.source_adapters.contracts import (
    FeedFormatError,
    Fetch,
    SourceAdapterError,
    SourceBatch,
    SourceRecord,
    checked_body,
    https_url,
    revision_digest,
)
from aelev_media_engine.source_adapters.markup import parse_html, published_time

FEED_CONTENT_TYPES = (
    "application/rss+xml",
    "application/atom+xml",
    "application/xml",
    "text/xml",
    "application/x-rss+xml",
)
MAX_FEED_BYTES = 1024 * 1024
_ATOM = "{http://www.w3.org/2005/Atom}"
_RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
_RSS_1 = "{http://purl.org/rss/1.0/}"
_DC_DATE = "{http://purl.org/dc/elements/1.1/}date"
_XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
_MAX_RECORDS = 200


class _FeedTree(ET.TreeBuilder):
    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise SourceAdapterError("Объявления DTD в лентах отключены")


async def read_feed(
    fetch: Fetch, url: str, *, cursor: str | None = None, include_content: bool = False
) -> SourceBatch:
    response = await fetch(
        https_url(url), headers={"Accept": ", ".join(FEED_CONTENT_TYPES)}, max_bytes=MAX_FEED_BYTES
    )
    body = checked_body(response, max_bytes=MAX_FEED_BYTES)
    effective_url = https_url(response.url)
    fingerprint = hashlib.sha256(
        bytes([include_content]) + effective_url.encode() + b"\x00" + body
    ).hexdigest()
    if cursor == fingerprint:
        return SourceBatch((), fingerprint)
    feed = _parse(body)
    base = _base(effective_url, feed)
    if feed.tag == _ATOM + "feed":
        items = feed.findall(_ATOM + "entry")
        parsed = (_atom_record(item, base, include_content=include_content) for item in items)
    elif feed.tag == "rss" and (channel := feed.find("channel")) is not None:
        items = channel.findall("item")
        base = _base(base, channel)
        parsed = (_rss_record(item, base, include_content=include_content) for item in items)
    elif feed.tag == _RDF + "RDF" and feed.find(_RSS_1 + "channel") is not None:
        items = feed.findall(_RSS_1 + "item")
        parsed = (_rdf_record(item, base, include_content=include_content) for item in items)
    else:
        raise SourceAdapterError("Ожидается RSS 1.0, RSS 2.0 или Atom 1.0")

    records = {(record.external_id, record.revision): record for record in parsed if record}
    if (items and not records) or len(records) > _MAX_RECORDS:
        raise SourceAdapterError("В ленте нет пригодных записей или превышен лимит порции")
    return SourceBatch(tuple(records.values()), fingerprint, advance_cursor=True)


def _parse(body: bytes) -> ET.Element:
    start = body.removeprefix(b"\xef\xbb\xbf").lstrip()[:32].lower()
    if start.startswith((b"<html", b"<!doctype html")):
        raise FeedFormatError(html=True)
    try:
        return ET.fromstring(body, parser=ET.XMLParser(target=_FeedTree()))
    except ET.ParseError as error:
        raise FeedFormatError(position=error.position) from error
    except (ValueError, LookupError) as error:
        raise FeedFormatError() from error


def _base(url: str, node: ET.Element) -> str:
    try:
        return urljoin(url, node.get(_XML_BASE, ""))
    except ValueError:
        return url


def _link(base: str, value: str | None) -> str | None:
    if not value:
        return None
    try:
        return https_url(urljoin(base, value))
    except (SourceAdapterError, ValueError):
        return None


def _text(node: ET.Element, name: str) -> str | None:
    field = node.find(name)
    if field is None:
        return None
    return "".join(field.itertext()).strip() or None


def _rss_record(item: ET.Element, base: str, *, include_content: bool) -> SourceRecord | None:
    guid = _text(item, "guid")
    link_field = item.find("link")
    record_base = _base(base, item)
    link_base = _base(record_base, link_field) if link_field is not None else record_base
    link = _link(link_base, _text(item, "link"))
    guid_field = item.find("guid")
    if not link and guid_field is not None and guid_field.get("isPermaLink", "true") == "true":
        link = _link(_base(record_base, guid_field), guid)
    if link is None:
        return None
    published = _rss_date(_text(item, "pubDate"))
    title = _text(item, "title")
    html = _text(item, "description") if include_content else None
    text = parse_html(html, include_text=True).text if html else None
    return _record(guid or link, link, published, title, text)


def _rdf_record(item: ET.Element, base: str, *, include_content: bool) -> SourceRecord | None:
    record_base = _base(base, item)
    link_field = item.find(_RSS_1 + "link")
    link_base = _base(record_base, link_field) if link_field is not None else record_base
    identity = _link(record_base, item.get(_RDF + "about"))
    link = _link(link_base, _text(item, _RSS_1 + "link")) or identity
    if link is None:
        return None
    title = _text(item, _RSS_1 + "title")
    published = published_time(_text(item, _DC_DATE))
    html = _text(item, _RSS_1 + "description") if include_content else None
    text = parse_html(html, include_text=True).text if html else None
    return _record(identity or link, link, published, title, text)


def _atom_record(item: ET.Element, base: str, *, include_content: bool) -> SourceRecord | None:
    item_id = _text(item, _ATOM + "id")
    if item_id is None:
        return None
    link = None
    for element in item.findall(_ATOM + "link"):
        if element.get("rel", "alternate") == "alternate":
            link = _link(_base(_base(base, item), element), element.get("href"))
            if link is not None:
                break
    if link is None:
        return None
    published = published_time(_text(item, _ATOM + "published"))
    version = _text(item, _ATOM + "updated")
    title = _text(item, _ATOM + "title")
    text = _atom_text(item) if include_content else None
    return _record(item_id, link, published, title, text, version)


def _atom_text(item: ET.Element) -> str | None:
    for field in ("content", "summary"):
        element = item.find(_ATOM + field)
        if element is None or element.get("src") is not None:
            continue
        if element.get("type") == "xhtml":
            value = " ".join(element.itertext()).strip()
        else:
            value = "".join(element.itertext()).strip()
            if element.get("type") == "html":
                return parse_html(value, include_text=True).text
        return value[:100_000] or None
    return None


def _record(
    identity: str,
    link: str,
    published: datetime | None,
    title: str | None,
    text: str | None,
    version: str | None = None,
) -> SourceRecord:
    if title:
        title = title[:300]
    external_id = identity if len(identity) <= 512 else "sha256:" + revision_digest(identity)
    revision = revision_digest(
        link, published.isoformat() if published else None, title, text, version
    )
    return SourceRecord(external_id, revision, link, published, title, text)


def _rss_date(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        result = parsedate_to_datetime(value)
        return result.astimezone(UTC) if result.utcoffset() is not None else None
    except (ValueError, TypeError, OverflowError):
        return None
