from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BaseModel, StringConstraints

from aelev_media_engine.editorial.models import Language
from aelev_media_engine.publication.control_route_models import ControlAttemptState
from aelev_media_engine.publication.schemas import Input, PreviewToken

MAX_CONTROL_TEXT = 32_000


def _without_nul(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Контрольный пост содержит недопустимый символ")
    return value


class ControlApprovalInput(Input):
    expected_route_token: PreviewToken
    scheduled_at: AwareDatetime | None = None
    title: (
        Annotated[
            str,
            StringConstraints(strip_whitespace=True, min_length=1, max_length=300),
            AfterValidator(_without_nul),
        ]
        | None
    ) = None
    text: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_CONTROL_TEXT),
        AfterValidator(_without_nul),
    ]


class ControlRouteView(BaseModel):
    id: UUID
    destination_id: UUID
    version: int
    platform_version: int
    destination_url: str
    language: Language
    adapter_key: str
    route_token: str
    qualified_at: datetime | None
    current: bool


class ControlApprovalView(BaseModel):
    id: UUID
    route_id: UUID
    scheduled_at: datetime
    title: str | None
    text: str
    attempt_state: ControlAttemptState | None
    rejection_message: str | None = None
    can_start_new_test: bool = False
    revoked_at: datetime | None
