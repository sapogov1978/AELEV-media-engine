from dataclasses import dataclass
from typing import Literal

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


@dataclass(frozen=True, slots=True)
class AnalyticsCapability:
    label: str
    access: AnalyticsAccess
    details: str | None = None
