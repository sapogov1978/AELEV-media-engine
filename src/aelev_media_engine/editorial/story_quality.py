"""Задание редактора, проверяемые ссылки и независимая оценка новости."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

PASS_SCORE = 85
MAX_VERSIONS = 3

type Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=8, max_length=500)]
type Mark = Annotated[int, Field(ge=0, le=100)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class StoryBrief(_Record):
    assumption: Note
    motivation: Note
    consequence: Note
    gain: Note
    lesson: Note


class ContextFragment(_Record):
    url: str
    text: str = Field(repr=False)


class StoryEvidence(_Record):
    claim: str
    url: str
    quote: str


class ContextCitation(_Record):
    fragment: int = Field(ge=1)
    claim: Note
    quote: str = Field(min_length=12, max_length=600)

    def check(self, context: tuple[ContextFragment, ...]) -> None:
        if (
            self.fragment > len(context)
            or self.quote not in context[self.fragment - 1].text
            or not self.quote.strip()
        ):
            raise ValueError("Цитата не совпадает с указанным фрагментом")


class RelatedStory(_Record):
    title: str
    summary: str


class StoryReview(_Record):
    interest: Mark
    clarity: Mark
    usefulness: Mark
    gain: Mark
    style: Mark
    headline: Mark
    supported: bool
    advice_fits: bool
    duplicate_of: Annotated[int, Field(ge=1)] | None
    feedback: Note

    @property
    def score(self) -> float:
        return (
            25 * self.interest
            + 20 * self.clarity
            + 20 * self.usefulness
            + 15 * self.gain
            + 15 * self.style
            + 5 * self.headline
        ) / 100

    @property
    def accepted(self) -> bool:
        return (
            self.score >= PASS_SCORE
            and self.supported
            and self.advice_fits
            and self.duplicate_of is None
        )

    def check(self, related: tuple[RelatedStory, ...]) -> None:
        if self.duplicate_of is not None and self.duplicate_of > len(related):
            raise ValueError("Литературный редактор указал неизвестный пост")
