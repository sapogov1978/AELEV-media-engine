"""Чтение поста и счётчика просмотров через публичный Telegram Post Widget."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from html.parser import HTMLParser

from aelev_media_engine.adapters.telegram.address import (
    TELEGRAM_PUBLIC_ORIGIN,
    canonical_telegram_channel_url,
)
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalRequestError, request_external

_CARD = "tgme_widget_message"
_BUBBLE = "tgme_widget_message_bubble"
_TEXT = "tgme_widget_message_text"
_PHOTO = "tgme_widget_message_photo_wrap"
_FOOTER = "tgme_widget_message_footer"
_INFO = "tgme_widget_message_info"
_VIEWS = "tgme_widget_message_views"
_DATE = "tgme_widget_message_date"
_CARD_CHILDREN = {"tgme_widget_message_user": "div", _BUBBLE: "div"}
_BUBBLE_CHILDREN = {
    "tgme_widget_message_bubble_logo": "a",
    "tgme_widget_message_bubble_tail": "i",
    "tgme_widget_message_author": "div",
    "tgme_widget_message_reactions": "div",
    _TEXT: "div",
    _PHOTO: "a",
    _FOOTER: "div",
}
_VOID = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "keygen",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_EMOJI_STYLE = re.compile(
    r"background-image:url\('//telegram\.org/img/emoji/[0-9]+/([0-9A-F]+)\.png'\)"
)
_MAX_PAGE_BYTES = 128 * 1024
_VIEW_COUNT = re.compile(r"([0-9]{1,10})(?:\.([0-9]{1,3}))?([KMB]?)")
_VIEW_MULTIPLIERS = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}


@dataclass(frozen=True, slots=True)
class TelegramPublicPost:
    text: str
    published_at: datetime
    has_photo: bool = False
    bold_title: str | None = None
    views: int | None = None
    views_rounded: bool = False


def _view_count(text: str) -> tuple[int | None, bool]:
    match = _VIEW_COUNT.fullmatch(text.strip())
    if match is None:
        return None, False
    whole, fraction, suffix = match.groups()
    if not suffix:
        return (int(whole), False) if fraction is None else (None, False)
    number = Decimal(f"{whole}.{fraction or '0'}") * _VIEW_MULTIPLIERS[suffix]
    return (int(number), True) if number <= 2**63 - 1 else (None, False)


class _InvalidWidget(ValueError):
    pass


def _declares_link(text: str, href: str) -> bool:
    if text.startswith(("http://", "https://")):
        return href == text
    if text.startswith("@"):
        return href.lower() == f"{TELEGRAM_PUBLIC_ORIGIN}/{text[1:].lower()}"
    if "@" in text:
        return href == f"mailto:{text}"
    return bool(text) and href in {f"http://{text}", f"https://{text}"}


class _PostWidget(HTMLParser):
    def __init__(self, username: str, message_id: int) -> None:
        super().__init__(convert_charrefs=True)
        self._address = f"{username}/{message_id}"
        self._url = f"{TELEGRAM_PUBLIC_ORIGIN}/{self._address}"
        self._stack: list[tuple[str, str]] = []
        self._found_card = False
        self._found_text = False
        self._has_photo = False
        self._bold_title: str | None = None
        self._in_text = False
        self._parts: list[str] = []
        self._inline: tuple[str, int] | None = None
        self._published_at: datetime | None = None
        self._view_parts: list[list[str]] = []
        self._views_nested = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = {name: value or "" for name, value in attrs}
        classes = fields.get("class", "").split()
        if any(name == "class" and _CARD in (value or "").split() for name, value in attrs):
            if (
                self._found_card
                or tag != "div"
                or len(fields) != len(attrs)
                or fields.get("data-post", "").lower() != self._address
                or (
                    "data-post-id" in fields
                    and fields["data-post-id"] != self._address.split("/")[1]
                )
            ):
                raise _InvalidWidget
            self._found_card = True
            self._stack.append((tag, _CARD))
            return
        if not self._stack:
            return

        parent = self._stack[-1][1]
        if parent == _VIEWS:
            self._views_nested = True
        role = ""
        children = (
            _CARD_CHILDREN if parent == _CARD else _BUBBLE_CHILDREN if parent == _BUBBLE else {}
        )
        if children:
            matching = children.keys() & set(classes)
            if len(matching) != 1:
                raise _InvalidWidget
            role = matching.pop()
            if tag != children[role] or len(fields) != len(attrs):
                raise _InvalidWidget

        if self._in_text:
            role = self._inline_start(tag, fields, parent, len(attrs))
        elif _PHOTO in classes:
            if role != _PHOTO or self._has_photo or fields.get("href", "").lower() != self._url:
                raise _InvalidWidget
            self._has_photo = True
        elif _TEXT in classes:
            if role != _TEXT or self._found_text or fields.keys() - {"class", "dir"}:
                raise _InvalidWidget
            if fields.get("dir", "auto") != "auto":
                raise _InvalidWidget
            self._found_text = self._in_text = True
        elif _INFO in classes and tag == "div" and parent == _FOOTER:
            role = _INFO
        elif _VIEWS in classes and tag == "span" and parent == _INFO:
            role = _VIEWS
            self._view_parts.append([])
        elif _DATE in classes:
            if (
                tag != "a"
                or self._published_at is not None
                or len(fields) != len(attrs)
                or fields.get("href", "").lower() != self._url
                or not any(role == _FOOTER for _, role in self._stack)
            ):
                raise _InvalidWidget
            role = _DATE
        elif tag == "time":
            if parent != _DATE or self._published_at is not None or len(fields) != len(attrs):
                raise _InvalidWidget
            try:
                timestamp = datetime.fromisoformat(fields.get("datetime", ""))
                if timestamp.utcoffset() is not None:
                    self._published_at = timestamp.astimezone(UTC)
            except (ValueError, OverflowError):
                raise _InvalidWidget from None
            if self._published_at is None:
                raise _InvalidWidget

        if tag not in _VOID:
            self._stack.append((tag, role))

    def _inline_start(self, tag: str, fields: dict[str, str], parent: str, attr_count: int) -> str:
        if len(fields) != attr_count:
            raise _InvalidWidget
        if tag == "b" and parent == _TEXT and not fields and not self._parts:
            return "bold_title"
        if tag == "br" and parent in {_TEXT, "bold_title"} and not fields:
            self._parts.append("\n")
            return ""
        if (
            tag == "a"
            and parent in {_TEXT, "bold_title"}
            and fields.keys() <= {"href", "rel", "target"}
        ):
            self._inline = (fields.get("href", ""), len(self._parts))
            return "link"
        if tag == "i" and parent in {_TEXT, "bold_title"} and fields.keys() == {"class", "style"}:
            sprite = _EMOJI_STYLE.fullmatch(fields["style"]) if fields["class"] == "emoji" else None
            if sprite is not None:
                self._inline = (sprite[1], len(self._parts))
                return "emoji"
        if tag == "b" and parent == "emoji" and not fields:
            return "emoji_text"
        raise _InvalidWidget

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self._in_text:
            if self._stack[-1][1] == "emoji":
                raise _InvalidWidget
            self._parts.append(data)
        elif self._stack and self._stack[-1][1] == _VIEWS:
            self._view_parts[-1].append(data)

    def handle_endtag(self, tag: str) -> None:
        if not self._stack:
            return
        opened, role = self._stack.pop()
        if opened != tag:
            raise _InvalidWidget
        if role == _TEXT:
            self._in_text = False
        elif role == "bold_title":
            self._bold_title = "".join(self._parts)
            if not self._bold_title.strip():
                raise _InvalidWidget
        elif role == _DATE and self._published_at is None:
            raise _InvalidWidget
        elif role in {"link", "emoji"}:
            assert self._inline is not None
            expected, start = self._inline
            text = "".join(self._parts[start:])
            self._inline = None
            if role == "link" and not _declares_link(text, expected):
                raise _InvalidWidget
            if role == "emoji" and text.encode().hex().upper() != expected:
                raise _InvalidWidget

    def result(self) -> TelegramPublicPost | None:
        text = "".join(self._parts)
        if self._stack or not text.strip() or self._published_at is None:
            return None
        if self._bold_title is not None and not text.startswith(self._bold_title + "\n\n"):
            return None
        views, rounded = (
            _view_count("".join(self._view_parts[0]))
            if len(self._view_parts) == 1 and not self._views_nested
            else (None, False)
        )
        return TelegramPublicPost(
            text,
            self._published_at,
            has_photo=self._has_photo,
            bold_title=self._bold_title,
            views=views,
            views_rounded=rounded,
        )


async def read_telegram_post(username: str, message_id: int) -> TelegramPublicPost | None:
    """Подтвердить текст, время и наличие фото у одного публичного поста."""
    channel = canonical_telegram_channel_url(f"{TELEGRAM_PUBLIC_ORIGIN}/{username}")
    if channel is None or type(message_id) is not int or not 0 < message_id < 2**31:
        return None
    normalized = channel.rsplit("/", 1)[1]
    url = f"{channel}/{message_id}?embed=1"
    try:
        response = await request_external(
            CredentialScope("telegram", f"@{normalized}", "read"),
            url,
            allowed_origins=(TELEGRAM_PUBLIC_ORIGIN,),
            allowed_content_types=("text/html",),
            max_body_bytes=_MAX_PAGE_BYTES,
            timeout_seconds=5,
            max_redirects=0,
        )
        if response.status_code != 200 or response.url != url:
            return None
        parser = _PostWidget(normalized, message_id)
        parser.feed(response.body.decode("utf-8"))
        parser.close()
    except (ExternalRequestError, ValueError):
        return None
    return parser.result()
