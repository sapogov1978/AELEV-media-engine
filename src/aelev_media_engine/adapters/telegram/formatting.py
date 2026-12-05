from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import JsonValue

from aelev_media_engine.publication.automatic_content import append_publication_tags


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


def render_telegram_post(
    *,
    title: str | None,
    text: str,
    source_url: str | None = None,
    editorial_tag: str | None = None,
    tags: Sequence[str] = (),
    has_photo: bool = False,
) -> RenderedTelegramPost | None:
    if not text.strip():
        return None
    parts = [value for value in (title, text, source_url, editorial_tag) if value is not None]
    content = append_publication_tags("\n\n".join(parts), tags)
    if any(char in content for char in ("\r", "\x00")) or content != content.strip():
        return None
    try:
        size = len(content.encode("utf-16-le")) // 2
        title_length = len((title or "").encode("utf-16-le")) // 2
    except UnicodeEncodeError:
        return None
    if size > (1024 if has_photo else 4096):
        return None
    return RenderedTelegramPost(content, title_length, has_photo)
