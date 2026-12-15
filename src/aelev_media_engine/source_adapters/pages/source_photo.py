"""Основное изображение, которое указал издатель на странице новости."""

import asyncio
from urllib.parse import urljoin, urlsplit

from aelev_media_engine.editorial import material_probe
from aelev_media_engine.editorial.images import IMAGE_MEDIA_TYPES, MAX_IMAGE_BYTES, validate_image
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import request_external
from aelev_media_engine.source_adapters.contracts import https_url
from aelev_media_engine.source_adapters.markup import parse_html


def accepts_photo_address(url: str) -> bool:
    try:
        address = urlsplit(https_url(url))
        return address.hostname not in {"t.me", "telegram.me"}
    except ValueError:
        return False


async def read_original_photo(url: str) -> tuple[bytes, str] | None:
    body = await material_probe.fetch_linked_article_page(url)
    if body is None:
        return None
    try:
        page = parse_html(body, include_text=False)
        if page.canonical and not material_probe.same_article(url, urljoin(url, page.canonical)):
            return None
        selected = page.og_image or page.twitter_image
        if not selected:
            return None
        photo = https_url(urljoin(url, selected))
        origin = urlsplit(url).netloc
        if urlsplit(photo).netloc.lower() != origin.lower():
            return None
    except ValueError:
        return None
    result = await request_external(
        CredentialScope("web", "article-photo", "read"),
        photo,
        allowed_origins=(f"https://{origin}",),
        allowed_content_types=tuple(IMAGE_MEDIA_TYPES.values()),
        max_body_bytes=MAX_IMAGE_BYTES,
        max_redirects=0,
        timeout_seconds=5,
    )
    if result.status_code != 200 or result.url != photo:
        return None
    media_type = await asyncio.to_thread(validate_image, result.body, result.content_type)
    return result.body, media_type
