import re
from typing import Annotated

from pydantic import BaseModel, Field

from aelev_media_engine.editorial.models import Draft, Language, MaterialKind, MaterialLanguage


class ReleaseLanguagesInput(BaseModel):
    version: Annotated[int, Field(ge=1)]
    languages: Annotated[tuple[Language, ...], Field(min_length=1)]


def material_audiences(
    language: MaterialLanguage | None, working_languages: tuple[Language, ...]
) -> tuple[Language, ...]:
    if language is None:
        return ()
    if language.base == "en":
        return working_languages
    return tuple(item for item in working_languages if item.base == language.base)


def available_release_languages(draft: Draft) -> tuple[Language, ...]:
    working = tuple(Language(value) for value in draft.working_languages)
    if draft.kind is not MaterialKind.EXTERNAL:
        return working
    return material_audiences(draft.material_language, working)


def release_languages(draft: Draft) -> tuple[Language, ...]:
    allowed = available_release_languages(draft)
    if draft.release_languages is None:
        return allowed
    return tuple(language for language in allowed if language in draft.release_languages)


def preserves_story_paragraphs(kind: MaterialKind, original: str, result: str) -> bool:
    """Сохранить структуру новости при автоматическом переводе или сокращении."""

    def count(text: str) -> int:
        return len(re.split(r"\n[ \t]*\n(?:[ \t]*\n)*", text.replace("\r\n", "\n").strip()))

    return kind is not MaterialKind.DEVELOPMENT or count(original) != 4 or count(result) == 4
