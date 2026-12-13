from dataclasses import dataclass, replace
from typing import Annotated, Literal, Self

from pydantic import Field

from aelev_media_engine.runtime_environment import runtime_environment

type CredentialPurpose = Literal["publication", "analytics"]
type AnalyticsAccess = Literal["public", "publication", "separate", "unavailable"]


@dataclass(frozen=True, slots=True)
class CredentialField:
    name: str
    label: str
    required: bool = True
    secret: bool = True
    purpose: CredentialPurpose = "publication"
    placeholder: str | None = None
    description: str | None = None


@dataclass(frozen=True, slots=True)
class DestinationField:
    label: str
    description: str
    placeholder: str | None = None


@dataclass(frozen=True, slots=True)
class BrowserAuthorization:
    start_path: str
    callback_path: str
    authorize_url: str
    developer_url: str
    instructions: str
    client_fields: tuple[str, ...]

    @staticmethod
    def public_origin() -> str:
        env = runtime_environment()
        return (env.get("AELEV_MEDIA_PUBLIC_URL") or env.get("RENDER_EXTERNAL_URL") or "").rstrip(
            "/"
        )

    def for_instance(self) -> Self:
        return replace(self, callback_path=self.public_origin() + self.callback_path)


@dataclass(frozen=True, slots=True)
class DeviceLink:
    start_path: str
    status_path: str
    instructions: str


@dataclass(frozen=True, slots=True)
class AnalyticsCapability:
    label: str
    access: AnalyticsAccess
    details: str | None = None


@dataclass(frozen=True, slots=True)
class PublicationTextLimit:
    field: Literal["text", "caption", "title"]
    maximum: Annotated[int, Field(gt=0)]
    unit: Literal["code_points", "utf16_units", "utf8_bytes", "weighted"]


@dataclass(frozen=True, slots=True)
class PublishedTextFormat:
    text: str
    used: int
    maximum: int
    unit: str
    format_version: str = "1"
