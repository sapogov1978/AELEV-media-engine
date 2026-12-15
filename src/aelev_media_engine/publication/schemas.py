from datetime import datetime
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SecretStr,
    StrictBool,
    StrictInt,
    StringConstraints,
    field_validator,
    model_validator,
)

from aelev_media_engine.adapters.account_fields import (
    AnalyticsCapability,
    BrowserAuthorization,
    CredentialPurpose,
    DestinationField,
    DeviceLink,
    PublicationTextLimit,
)
from aelev_media_engine.adapters.discovery import normalize_destination
from aelev_media_engine.editorial.image_api import DraftImageView
from aelev_media_engine.editorial.material_policy import ReleaseLanguagesInput
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.editorial.review import LanguageReviewState
from aelev_media_engine.jobs import as_utc
from aelev_media_engine.publication.models import CredentialMode, ManualDeliveryState
from aelev_media_engine.sources.schemas import Label, WebURL


def _https_account(value: str) -> str:
    if urlsplit(value).scheme != "https":
        raise ValueError("Укажите HTTPS-адрес аккаунта")
    return value


type AccountURL = Annotated[WebURL, AfterValidator(_https_account)]
type AdapterKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")]
type AccountCredentials = dict[str, SecretStr]
type PreviewToken = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
type ApprovalBlock = Literal[
    "material_language_required",
    "choose_destinations",
    "unavailable_platforms",
    "duplicate_destinations",
    "review_pending",
    "image_required",
    "cover_required",
    "expired",
    "source_unavailable",
    "automatic_route_unavailable",
]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class DestinationInput(Input):
    language: Language
    url: AccountURL | None = Field(
        default=None,
        description="HTTPS-адрес аккаунта. Для отключённого назначения можно опустить.",
    )
    enabled: bool = True
    credentials: AccountCredentials | None = Field(
        default=None, repr=False, description="Полный набор полей доступа для этого назначения."
    )

    @field_validator("url")
    @classmethod
    def normalize_account(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return normalize_destination(value)

    @model_validator(mode="after")
    def enabled_destination_has_url(self) -> Self:
        if self.enabled and self.url is None:
            raise ValueError("Укажите адрес активного языкового назначения")
        return self


class PlatformInput(Input):
    name: Label
    destinations: Annotated[tuple[DestinationInput, ...], Field(min_length=1)]
    enabled: bool = True
    adapter: AdapterKey | None = Field(
        default=None,
        description="Ключ из GET /api/v1/channels/adapters. По умолчанию подбор по адресам.",
    )
    credential_mode: CredentialMode | None = Field(
        default=None, description="Общий доступ `shared` или отдельный `separate`."
    )
    credentials: AccountCredentials | None = Field(
        default=None, repr=False, description="Общий доступ для активных языковых назначений."
    )

    @model_validator(mode="after")
    def distinct_destinations(self) -> Self:
        if len({destination.language for destination in self.destinations}) != len(
            self.destinations
        ):
            raise ValueError("Укажите по одному назначению для каждого языка")
        urls = [destination.url for destination in self.destinations if destination.url is not None]
        if len(set(urls)) != len(urls):
            raise ValueError("Укажите разные адреса для языковых назначений")
        return self


class PlatformUpdate(PlatformInput):
    expected_version: Annotated[int, Field(ge=1)]


class DestinationView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    language: Language
    url: str | None
    enabled: bool
    credentials_configured: bool = False
    credential_fields: list[str] | None = None
    control_route_id: UUID | None = None
    qualified_at: datetime | None = Field(
        default=None, description="Время подтверждения контрольной публикации для аккаунта."
    )


class AdapterFieldView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    label: str
    required: bool
    secret: bool
    purpose: CredentialPurpose = "publication"
    placeholder: str | None = None
    description: str | None = None


class PlatformAdapterView(BaseModel):
    key: str
    display_name: str
    fields: list[AdapterFieldView]
    destination_field: DestinationField | None = None
    analytics: tuple[AnalyticsCapability, ...] = ()
    text_limits: tuple[PublicationTextLimit, ...] = ()
    browser_authorization: BrowserAuthorization | None = None
    device_link: DeviceLink | None = None


class PlatformView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    enabled: bool
    version: int
    adapter: str | None = None
    credential_mode: CredentialMode = "shared"
    shared_credentials_configured: bool = False
    shared_credential_fields: list[str] | None = None
    destinations: list[DestinationView]


class AdapterRequestDestination(BaseModel):
    language: Language
    url: str


class AdapterRequestView(BaseModel):
    platform_id: UUID
    name: str
    version: int
    destinations: list[AdapterRequestDestination]


class SelectionInput(Input):
    expected_version: Annotated[int, Field(ge=0, description="Версия выбора из предпросмотра")]
    own_languages: ReleaseLanguagesInput | None = Field(
        default=None, description="Сохранить языки собственного поста вместе с площадками."
    )
    release_languages: ReleaseLanguagesInput | None = Field(
        default=None, description="Сохранить языки выпуска и площадки в одной операции."
    )
    platform_names: Annotated[
        frozenset[Label], Field(description="Названия площадок с каналами на выбранных языках")
    ]
    automatic_routes: dict[UUID, UUID] = Field(
        default_factory=dict,
        description=(
            "ID назначения и ID маршрута из available_automatic_routes. "
            "Без явного выбора площадка использует активные назначения на языках выпуска."
        ),
    )

    @model_validator(mode="after")
    def single_language_selection(self) -> Self:
        if self.own_languages is not None and self.release_languages is not None:
            raise ValueError("Передайте один список языков выпуска")
        return self


class ApproveInput(Input):
    expected_preview_token: PreviewToken
    include_fact_citations: StrictBool | None = Field(
        default=None, description="Добавить ссылки фактчекинга к собственному посту."
    )
    publish_now: StrictBool = Field(
        default=False, description="Начать отправку в готовые назначения сразу после согласования."
    )
    scheduled_at: Annotated[
        AwareDatetime | None, Field(description="Плановое время выпуска собственного поста")
    ] = None


class Target(BaseModel):
    platform_id: UUID
    platform_name: str
    platform_version: int
    destination_version: int | None = Field(
        default=None,
        description="Версия назначения собственного поста без учёта смены данных доступа.",
        exclude_if=lambda value: value is None,
    )
    destination_id: UUID
    language: Language
    url: str
    revision_id: UUID | None
    report_id: UUID | None
    mode: Literal["manual", "automatic"] = "manual"
    route_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    route_version: int | None = Field(default=None, exclude_if=lambda value: value is None)


class ChannelSelectionInput(Input):
    included: StrictBool = Field(description="Выпускать эту новость в выбранном канале.")


class DevelopmentChannel(BaseModel):
    destination_id: UUID
    platform_id: UUID
    platform_name: str
    language: Language
    included: bool


class AutomaticRouteOption(BaseModel):
    destination_id: UUID
    platform_name: str
    language: Language
    destination_url: str
    route_id: UUID
    route_version: int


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


class DestinationText(BaseModel):
    destination_id: UUID
    platform_name: str
    language: Language
    fingerprint: str
    title: str | None
    text: str
    rendered: str
    used: int
    maximum: int
    unit: str
    state: Literal["fits", "over_limit", "proposed", "approved", "invalid"]
    reason: str | None = None


class PublicationSource(BaseModel):
    model_config = ConfigDict(frozen=True)

    url: str
    attribution: Literal["link", "forward"] | None


class ExternalPlanView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    score: int | None
    ranking: dict[str, JsonValue] | None
    slot_at: datetime | None
    slot_until: datetime | None
    urgent: bool
    started: bool = False

    @field_validator("slot_at", "slot_until")
    @classmethod
    def utc_slot(cls, value: datetime | None) -> datetime | None:
        return as_utc(value) if value is not None else None


class OwnReleaseView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    draft_id: UUID
    scheduled_at: datetime | None
    publish_now: bool


class PublicationPreview(BaseModel):
    draft_id: UUID
    draft_version: int
    selection_version: int
    texts_ready: bool
    include_fact_citations: bool = True
    tags: list[str] = Field(default_factory=list)
    available_platform_names: list[str]
    development_channels: list[DevelopmentChannel] = Field(default_factory=list)
    selected_platform_names: list[str]
    unavailable_platform_names: list[str]
    languages: dict[Language, PublicationText]
    variants_allowed: bool = False
    destination_texts: list[DestinationText] = Field(default_factory=list)
    release_languages: tuple[Language, ...] = ()
    image: DraftImageView | None
    source: PublicationSource | None
    targets: list[Target]
    blocker: ApprovalBlock | None
    preview_token: str
    approval: ApprovalView | None
    available_automatic_routes: list[AutomaticRouteOption] = Field(default_factory=list)
    selected_automatic_routes: dict[str, str] = Field(default_factory=dict)
    external_plan: ExternalPlanView | None = None
    own_release: OwnReleaseView | None = None
    own_release_ready: bool = False
    own_immediate_available: bool = False


class DeliveryPause(Input):
    paused: StrictBool


class ScheduleInput(Input):
    expected_scheduled_at: AwareDatetime | None = Field(
        default=None, description="Прежнее время выпуска при переносе"
    )
    approval_id: Annotated[UUID, Field(description="ID подтверждения из поля approval.id")]
    scheduled_at: Annotated[
        AwareDatetime | None,
        Field(description="Время с часовым поясом для собственного поста"),
    ] = None


class ScheduledDestination(BaseModel):
    destination_id: UUID
    platform: str
    language: Language
    url: str
    state: ManualDeliveryState | Literal["pending"]
    attempt_id: UUID | None
    publication_url: str | None


class ScheduleView(BaseModel):
    draft_id: UUID
    approval_id: UUID
    approval_current: bool
    scheduled_at: datetime | None
    expires_at: datetime | None
    destinations: list[ScheduledDestination]
    automatic_targets: list[Target] = Field(default_factory=list)
    source_removed: bool = Field(default=False, exclude_if=lambda value: not value)


type DailyLimit = Annotated[StrictInt, Field(ge=0, le=2_147_483_647)]


class DevelopmentQuotaView(BaseModel):
    daily_limit: DailyLimit = Field(
        description="Сколько новостей разработки может выйти на каждой площадке за сутки"
    )


class DevelopmentQuotaInput(Input):
    daily_limit: DailyLimit
    expected_limit: DailyLimit | None = Field(
        default=None, description="Предыдущее значение при редактировании настройки"
    )


class ExternalQuotaInput(Input):
    daily_limit: Annotated[
        StrictInt,
        Field(ge=0, le=2_147_483_647, description="Количество новых внешних выпусков в сутки"),
    ]
    timezone: Annotated[str, StringConstraints(min_length=1, max_length=128)]


class ExternalQuotaView(ExternalQuotaInput):
    used: int
    resets_at: datetime
