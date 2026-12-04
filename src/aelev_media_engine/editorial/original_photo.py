import asyncio
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.image_storage import ImageStorage, ImageStorageUnavailable
from aelev_media_engine.editorial.images import (
    IMAGE_MEDIA_TYPES,
    MAX_IMAGE_BYTES,
    InvalidDraftImage,
    attach_image,
    validate_image,
)
from aelev_media_engine.editorial.models import Draft, DraftImage
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalRequestError, request_external
from aelev_media_engine.source_adapters.telegram_preview import TELEGRAM_PREVIEW_ORIGIN
from aelev_media_engine.sources.editorial import require_editorial_photo_access
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
)

_POST = re.compile(
    r"https://(?:t\.me|telegram\.me)/(?:s/)?([a-z][a-z0-9_]{3,31})/([1-9][0-9]{0,9})"
    r"(?:[?#][^\s]*)?",
    re.I,
)
_PHOTO = re.compile(
    r"""(?:^|;)\s*background-image\s*:\s*url\(\s*(['"])"""
    r"(https://cdn[0-9]{1,2}\.telesco\.pe/file/[A-Za-z0-9._/-]+)\1\s*\)"
)
_IGNORED = {"script", "style", "template", "noscript"}


class _OriginalPhoto(HTMLParser):
    def __init__(self, post: str, post_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.post = post
        self.post_url = post_url
        self.photo: str | None = None
        self._cards = 0
        self._protected = False
        self._depth = 0
        self._ignored: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _IGNORED:
            self._ignored.append(tag)
        if self._ignored:
            return
        fields = dict(attrs)
        classes = (fields.get("class") or "").split()
        if tag == "div":
            if "tgme_widget_message" in classes:
                self._cards += 1
                if (fields.get("data-post") or "").lower() == self.post and not self._depth:
                    self._depth = 1
                    self._protected = "tgme_widget_message_protected" in classes or fields.get(
                        "data-protected"
                    ) in {"1", "true"}
                    return
            if self._depth:
                self._depth += 1
        if (
            self._depth
            and not self._protected
            and tag == "a"
            and self.photo is None
            and "tgme_widget_message_photo_wrap" in classes
            and (fields.get("href") or "").casefold() == self.post_url
        ):
            match = _PHOTO.search(fields.get("style") or "")
            if match is not None:
                self.photo = match[2]

    def handle_endtag(self, tag: str) -> None:
        if self._ignored:
            if tag == self._ignored[-1]:
                self._ignored.pop()
            return
        if tag == "div" and self._depth:
            self._depth -= 1

    def result(self) -> str | None:
        return self.photo if self._cards == 1 and self._depth == 0 else None


async def read_original_photo(source_url: str | None) -> tuple[bytes, str] | None:
    post = _POST.fullmatch(source_url or "")
    if post is None or int(post[2]) >= 2**31:
        return None
    username = post[1].lower()
    identifier = f"{username}/{post[2]}"
    source = f"{TELEGRAM_PREVIEW_ORIGIN}/{identifier}"
    scope = CredentialScope("telegram", f"@{username}", "read")
    page = await request_external(
        scope,
        f"{source}?embed=1",
        allowed_origins=(TELEGRAM_PREVIEW_ORIGIN,),
        allowed_content_types=("text/html",),
        max_body_bytes=512 * 1024,
        timeout_seconds=5,
        max_redirects=0,
    )
    if page.status_code != 200 or page.url != f"{source}?embed=1":
        return None
    parser = _OriginalPhoto(identifier, source)
    try:
        parser.feed(page.body.decode("utf-8", errors="replace"))
        parser.close()
    except (AssertionError, ValueError):
        return None
    photo_url = parser.result()
    if photo_url is None:
        return None
    photo = await request_external(
        scope,
        photo_url,
        allowed_origins=(f"https://{urlsplit(photo_url).netloc}",),
        allowed_content_types=tuple(IMAGE_MEDIA_TYPES.values()),
        max_body_bytes=MAX_IMAGE_BYTES,
        timeout_seconds=5,
        max_redirects=0,
    )
    if photo.status_code != 200 or photo.url != photo_url:
        return None
    media_type = await asyncio.to_thread(validate_image, photo.body, photo.content_type)
    return photo.body, media_type


async def attach_original_photo(
    session: AsyncSession,
    storage: ImageStorage,
    draft: Draft,
    *,
    version: int,
    actor_id: UUID,
) -> DraftImage | None:
    photo = await read_original_photo(draft.source_url)
    if photo is None:
        return None
    content, media_type = photo
    return await attach_image(
        session,
        storage,
        draft,
        version=version,
        actor_id=actor_id,
        content=content,
        media_type=media_type,
    )


async def attach_initial_original_photo(
    session: AsyncSession, storage: ImageStorage, draft: Draft, *, actor_id: UUID
) -> None:
    if _POST.fullmatch(draft.source_url or "") is None:
        return
    try:
        if draft.source_revision_id is not None:
            await require_editorial_photo_access(session, draft.source_revision_id)
        await attach_original_photo(
            session, storage, draft, version=draft.version, actor_id=actor_id
        )
    except (
        ExternalRequestError,
        ImageStorageUnavailable,
        InvalidDraftImage,
        SourceConflict,
        SourceNotFound,
        SourcePermissionDenied,
    ):
        # Редактор может повторить получение фото после создания черновика.
        return
