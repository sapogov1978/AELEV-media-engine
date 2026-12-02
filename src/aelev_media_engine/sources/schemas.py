from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)


class SourceKind(StrEnum):
    DEVELOPMENT = "development"
    EXTERNAL = "external"


class SourceStatus(StrEnum):
    CANDIDATE = "candidate"
    ACTIVE = "active"
    PAUSED = "paused"
    ARCHIVED = "archived"


class SourceAccess(StrEnum):
    UNVERIFIED = "unverified"
    PUBLIC = "public"
    AUTHORIZED = "authorized"
    REVOKED = "revoked"
    EDITOR_PROVIDED = "editor_provided"


class SourceOperation(StrEnum):
    VIEW = "view"
    STORE = "store"
    MODEL = "model"
    REUSE = "reuse"


def _web_url(value: str) -> str:
    if any(character.isspace() or ord(character) < 32 for character in value):
        raise ValueError("Недопустимый адрес источника")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        raise ValueError("Недопустимый адрес источника") from None
    if (
        parsed.scheme not in {"http", "https"}
        or not hostname
        or parsed.username is not None
        or "\\" in parsed.netloc
    ):
        raise ValueError("Недопустимый адрес источника")
    return value


def _database_text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Текст содержит недопустимый символ")
    return value


type WebURL = Annotated[
    str, StringConstraints(min_length=1, max_length=2048), AfterValidator(_web_url)
]
type Label = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=300),
    AfterValidator(_database_text),
]
type ExternalID = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=512),
    AfterValidator(_database_text),
]
type AdapterName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,39}$")]
type Cursor = Annotated[
    str, StringConstraints(min_length=1, max_length=2048), AfterValidator(_database_text)
]
type PolicyVersion = Annotated[int, Field(ge=1)]
type PollInterval = Annotated[int, Field(ge=1, le=2_147_483_647)]


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class SourceRegistration(InputModel):
    adapter: AdapterName
    external_id: ExternalID
    display_name: Label
    url: WebURL
    poll_interval_seconds: PollInterval | None = None


class SourceDraft(SourceRegistration):
    kind: SourceKind = SourceKind.EXTERNAL


class SourceConfirmation(InputModel):
    access: SourceAccess
    permissions: frozenset[SourceOperation] = frozenset()
    credential_id: UUID | None = None


class SourceUpdate(InputModel):
    display_name: Label | None = None
    url: WebURL | None = None
    permissions: frozenset[SourceOperation] | None = None
    poll_interval_seconds: PollInterval | None = None
    status: Literal[SourceStatus.ACTIVE, SourceStatus.PAUSED] | None = None
    access: (
        Literal[
            SourceAccess.PUBLIC,
            SourceAccess.AUTHORIZED,
            SourceAccess.REVOKED,
            SourceAccess.EDITOR_PROVIDED,
        ]
        | None
    ) = None
    credential_id: UUID | None = None

    @property
    def confirms_access(self) -> bool:
        return self.access is not None and self.access is not SourceAccess.REVOKED

    @model_validator(mode="after")
    def validate_patch(self) -> Self:
        if not self.model_fields_set or any(
            field in self.model_fields_set and getattr(self, field) is None
            for field in ("display_name", "url", "permissions", "status", "access")
        ):
            raise ValueError("Укажите изменяемые поля")
        if self.status is SourceStatus.ACTIVE and not self.confirms_access:
            raise ValueError("Для активации укажите доступ к источнику")
        if self.status is SourceStatus.PAUSED and self.access is not None:
            raise ValueError("При паузе опустите поле access")
        if "credential_id" in self.model_fields_set and self.access is not SourceAccess.AUTHORIZED:
            raise ValueError("Учётная запись доступна при авторизованном доступе")
        return self


class SourceImportEvent(InputModel):
    external_id: ExternalID
    revision: ExternalID
    url: WebURL
    published_at: AwareDatetime | None = None
    title: Label | None = None
    text: (
        Annotated[
            str, StringConstraints(min_length=1, max_length=100_000), AfterValidator(_database_text)
        ]
        | None
    ) = None
    deleted: bool = False


class SourceImportBatch(InputModel):
    source_id: UUID
    records: Annotated[tuple[SourceImportEvent, ...], Field(max_length=100)]
    expected_cursor: Cursor | None = None
    next_cursor: Cursor | None = None
    advance_cursor: bool = False
    initial_complete: bool = False
    expected_version: PolicyVersion | None = None

    @model_validator(mode="after")
    def validate_checkpoint(self) -> Self:
        if not self.advance_cursor and (
            self.expected_cursor is not None
            or self.next_cursor is not None
            or self.initial_complete
        ):
            raise ValueError("Продвижение курсора требуется для подтверждения чтения истории")
        if not self.records and not self.advance_cursor:
            raise ValueError("Укажите хотя бы одну запись или подтверждение чтения")
        return self


class ManualImport(InputModel):
    source_name: Label
    url: WebURL
    published_at: AwareDatetime | None = None


class SourceView(BaseModel):
    id: UUID
    adapter: str
    external_id: str
    display_name: str
    url: str
    kind: SourceKind
    access: SourceAccess
    status: SourceStatus
    permissions: list[SourceOperation]
    poll_interval_seconds: int | None
    has_credentials: bool
    cursor: str | None
    policy_version: int
    last_read_at: datetime | None
    initial_completed_at: datetime | None


class ImportedSourceRevision(BaseModel):
    revision_id: UUID
    job_id: UUID
    created: bool


class SourceImportResult(BaseModel):
    source_id: UUID
    cursor: str | None
    initial_completed_at: datetime | None
    records: list[ImportedSourceRevision]


class SourceRevisionView(BaseModel):
    id: UUID
    source_id: UUID
    source_version: int
    source_name: str
    source_external_id: str
    external_id: str
    revision: str
    url: str
    published_at: datetime | None
    received_at: datetime
    prepared_at: datetime | None
    deleted: bool
    title: str | None = None
    text: str | None = None


class DevelopmentHistory(BaseModel):
    available: bool
    required: int
    confirmed: int
    completed: int
    events: list[SourceRevisionView]
    undated: list[SourceRevisionView]
