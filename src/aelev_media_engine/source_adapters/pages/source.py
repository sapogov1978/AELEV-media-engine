import hashlib
from email.message import Message
from urllib.parse import urljoin, urlsplit

from aelev_media_engine.source_adapters.contracts import (
    Fetch,
    SourceAdapterError,
    SourceBatch,
    SourceRecord,
    checked_body,
    https_url,
    revision_digest,
)
from aelev_media_engine.source_adapters.markup import check_page_title, parse_html, published_time

PAGE_CONTENT_TYPES = ("text/html", "application/xhtml+xml")
MAX_PAGE_BYTES = 1024 * 1024


async def read_web_page(
    fetch: Fetch, url: str, *, cursor: str | None = None, include_content: bool = False
) -> SourceBatch:
    source_url = https_url(url)
    response = await fetch(
        source_url, headers={"Accept": ", ".join(PAGE_CONTENT_TYPES)}, max_bytes=MAX_PAGE_BYTES
    )
    body = checked_body(response, max_bytes=MAX_PAGE_BYTES)
    final_url = https_url(response.url)
    fingerprint = hashlib.sha256(
        bytes([include_content]) + final_url.encode() + b"\x00" + body
    ).hexdigest()
    content_type = response.header("content-type") or "text/html"
    document = parse_html(_decode(body, content_type), include_text=include_content)
    check_page_title(document.title)
    if cursor == fingerprint:
        return SourceBatch((), fingerprint)
    public_link = _same_origin_canonical(final_url, document.canonical)
    published_at = published_time(document.published)
    title = document.title
    text = document.text
    record = SourceRecord(
        external_id=revision_digest("public-page", source_url),
        revision=revision_digest(
            public_link, published_at.isoformat() if published_at else None, title, text
        ),
        url=public_link,
        published_at=published_at,
        title=title,
        text=text,
    )
    return SourceBatch((record,), fingerprint, advance_cursor=True)


def _decode(body: bytes, content_type: str) -> str:
    headers = Message()
    headers["Content-Type"] = content_type
    encoding = headers.get_content_charset() or "utf-8-sig"
    try:
        return body.decode(encoding)
    except (UnicodeError, LookupError, ValueError) as error:
        raise SourceAdapterError("Некорректная кодировка публичной страницы") from error


def _same_origin_canonical(final_url: str, declared: str | None) -> str:
    if not declared:
        return final_url
    try:
        candidate = https_url(urljoin(final_url, declared))
    except (SourceAdapterError, ValueError):
        return final_url
    original = urlsplit(final_url)
    canonical = urlsplit(candidate)
    return candidate if canonical.hostname == original.hostname else final_url
