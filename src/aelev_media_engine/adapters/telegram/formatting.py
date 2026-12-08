from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import JsonValue

from aelev_media_engine.adapters.account_fields import PublicationTextLimit, PublishedTextFormat
from aelev_media_engine.publication.automatic_content import append_publication_tags
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest

TEXT_LIMIT = PublicationTextLimit("text", 4096, "utf16_units")
CAPTION_LIMIT = PublicationTextLimit("caption", 1024, "utf16_units")


@dataclass(frozen=True, slots=True)
class RenderedTelegramPost:
    text: str
    title_length: int
    has_photo: bool

    @property
    def method(self) -> Literal["sendMessage", "sendPhoto"]:
        return "sendPhoto" if self.has_photo else "sendMessage"

    @property
    def content_key(self) -> Literal["text", "caption"]:
        return "caption" if self.has_photo else "text"

    @property
    def entities_key(self) -> Literal["entities", "caption_entities"]:
        return "caption_entities" if self.has_photo else "entities"

    def parameters(self) -> dict[str, JsonValue]:
        parameters: dict[str, JsonValue] = {self.content_key: self.text}
        if self.title_length:
            parameters[self.entities_key] = [
                {"type": "bold", "offset": 0, "length": self.title_length}
            ]
        if not self.has_photo:
            parameters["link_preview_options"] = {"is_disabled": True}
        return parameters

    def matches(self, result: dict[str, object]) -> bool:
        if result.get(self.content_key) != self.text:
            return False
        if not self.title_length:
            return True
        entities = result.get(self.entities_key)
        bold = {"type": "bold", "offset": 0, "length": self.title_length}
        return isinstance(entities, list) and bold in entities


def _format_post(
    *,
    title: str | None,
    text: str,
    source_url: str | None = None,
    editorial_tag: str | None = None,
    tags: Sequence[str] = (),
    has_photo: bool = False,
) -> tuple[PublishedTextFormat, int]:
    if not text.strip():
        raise ValueError("Введите текст поста Telegram")
    parts = [value for value in (title, text, source_url, editorial_tag) if value is not None]
    content = append_publication_tags("\n\n".join(parts), tags)
    if any(char in content for char in ("\r", "\x00")) or content != content.strip():
        raise ValueError("Проверьте пробелы и управляющие символы в посте Telegram")
    try:
        size = len(content.encode("utf-16-le")) // 2
        title_length = len((title or "").encode("utf-16-le")) // 2
    except UnicodeEncodeError as exc:
        raise ValueError("Проверьте символы поста Telegram") from exc
    limit = CAPTION_LIMIT if has_photo else TEXT_LIMIT
    return PublishedTextFormat(content, size, limit.maximum, limit.unit), title_length


def preview_format(request: AutomaticDeliveryRequest) -> PublishedTextFormat:
    if request.source_attribution == "forward":
        raise ValueError("Для поста в Telegram нужна ссылка на источник")
    measured, _ = _format_post(
        title=request.title,
        text=request.text,
        source_url=request.source_url,
        editorial_tag=request.editorial_tag,
        tags=request.tags,
        has_photo=request.image is not None,
    )
    return measured


def render_telegram_post(
    *,
    title: str | None,
    text: str,
    source_url: str | None = None,
    editorial_tag: str | None = None,
    tags: Sequence[str] = (),
    has_photo: bool = False,
) -> RenderedTelegramPost | None:
    try:
        measured, title_length = _format_post(
            title=title,
            text=text,
            source_url=source_url,
            editorial_tag=editorial_tag,
            tags=tags,
            has_photo=has_photo,
        )
    except ValueError:
        return None
    if measured.used > measured.maximum:
        return None
    return RenderedTelegramPost(measured.text, title_length, has_photo)
