from datetime import datetime
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    model_validator,
)

from aelev_media_engine.editorial.image_api import DraftImageView
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.editorial.review import LanguageReviewState
from aelev_media_engine.sources.schemas import Label, WebURL


def _https_account(value: str) -> str:
    if urlsplit(value).scheme != "https":
        raise ValueError("Укажите HTTPS-адрес аккаунта")
    return value


type AccountURL = Annotated[WebURL, AfterValidator(_https_account)]
type PreviewToken = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
type ApprovalBlock = Literal[
    "choose_destinations",
    "unavailable_platforms",
    "review_pending",
    "expired",
    "source_unavailable",
]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class DestinationInput(Input):
    language: Language
    url: AccountURL
    enabled: bool = True


class PlatformInput(Input):
    name: Label
    destinations: tuple[DestinationInput, DestinationInput, DestinationInput]
    enabled: bool = True

    @model_validator(mode="after")
    def distinct_destinations(self) -> Self:
        if {destination.language for destination in self.destinations} != set(Language):
            raise ValueError("Укажите три назначения, по одному для каждого языка")
        if len({destination.url for destination in self.destinations}) != len(Language):
            raise ValueError("Укажите разные адреса для языковых назначений")
        return self


class PlatformUpdate(PlatformInput):
    expected_version: Annotated[int, Field(ge=1)]


class DestinationView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    language: Language
    url: str
    enabled: bool
    mode: Literal["manual"] = "manual"


class PlatformView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    enabled: bool
    version: int
    destinations: list[DestinationView]


class SelectionInput(Input):
    expected_version: Annotated[int, Field(ge=0, description="Версия выбора из предпросмотра")]
    platform_names: Annotated[
        frozenset[Label], Field(description="Названия площадок из available_platform_names")
    ]


class ApproveInput(Input):
    expected_preview_token: PreviewToken


class Target(BaseModel):
    platform_id: UUID
    platform_name: str
    platform_version: int
    destination_id: UUID
    language: Language
    url: str
    revision_id: UUID | None
    report_id: UUID | None
    mode: Literal["manual"] = "manual"


class ApprovalView(BaseModel):
    id: UUID
    editor_id: UUID
    created_at: datetime
    review_id: UUID
    image_id: UUID | None
    draft_version: int
    selection_version: int
    targets: list[Target]
    current: bool


class PublicationText(BaseModel):
    title: str | None
    text: str | None
    review_state: LanguageReviewState
    revision_id: UUID | None
    report_id: UUID | None


class PublicationPreview(BaseModel):
    draft_id: UUID
    draft_version: int
    selection_version: int
    available_platform_names: list[str]
    selected_platform_names: list[str]
    unavailable_platform_names: list[str]
    languages: dict[Language, PublicationText]
    image: DraftImageView | None
    targets: list[Target]
    blocker: ApprovalBlock | None
    preview_token: str
    approval: ApprovalView | None


class DeliveryPause(Input):
    paused: StrictBool


class ManualPublication(BaseModel):
    platform: str
    destination_url: str
    language: Language
    title: str | None
    text: str
    image: DraftImageView | None
    source_url: str | None
