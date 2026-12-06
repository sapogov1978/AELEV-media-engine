from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Protocol, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StringConstraints,
    model_validator,
)

from aelev_media_engine.editorial.models import Language

type MetricId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")]
type MetricCount = Annotated[StrictInt, Field(ge=-(2**63), le=2**63 - 1)]


class Metric(StrEnum):
    VIEWS = "views"
    IMPRESSIONS = "impressions"
    REACH = "reach"
    REACTIONS = "reactions"
    COMMENTS = "comments"
    SHARES = "shares"
    CLICKS = "clicks"
    AUDIENCE_CHANGE = "audience_change"


class Unavailable(StrEnum):
    UNSUPPORTED = "unsupported"
    NOT_REPORTED = "not_reported"
    ACCESS_DENIED = "access_denied"
    TEMPORARILY_UNAVAILABLE = "temporarily_unavailable"
    UNVERIFIED_LINK = "unverified_link"


class Reading(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    value: MetricCount | None = None
    basis: MetricId | None = None
    unit: Literal["count"] = "count"
    reason: Unavailable | None = None

    @model_validator(mode="after")
    def consistency(self) -> Self:
        if self.value is None:
            if self.reason is None or self.basis is not None:
                raise ValueError("Для недоступной метрики укажите причину")
        elif self.basis is None or self.reason is not None:
            raise ValueError("Для измеренной метрики укажите основу сравнения")
        return self


@dataclass(frozen=True, slots=True)
class PublicationProof:
    attempt_id: UUID
    route_id: UUID
    destination_id: UUID
    destination_url: str
    language: Language
    provider_reference: str
    provider_post_id: str | None
    source_url: str | None
    confirmed_at: datetime
    credential_ref: str = field(repr=False)


class LinkObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    url: Annotated[str, StringConstraints(min_length=1, max_length=2048)]
    value: Annotated[MetricCount, Field(ge=0)]
    basis: MetricId


class ProviderSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider_reference: Annotated[str, StringConstraints(min_length=1, max_length=512)]
    provider_post_id: Annotated[str, StringConstraints(min_length=1, max_length=128)] | None = None
    destination_url: Annotated[str, StringConstraints(min_length=1, max_length=2048)]
    measured_at: AwareDatetime
    source: MetricId
    schema_version: Annotated[StrictInt, Field(ge=1, le=2**31 - 1)] = 1
    metrics: dict[Metric, Reading]
    link_clicks: LinkObservation | None = None

    @model_validator(mode="after")
    def counter_values(self) -> Self:
        for metric, reading in self.metrics.items():
            if metric is not Metric.AUDIENCE_CHANGE and reading.value is not None:
                if reading.value < 0:
                    raise ValueError("Счётчик метрики должен быть неотрицательным")
        return self


class MetricsUnavailable(RuntimeError):
    def __init__(self, reason: Unavailable) -> None:
        super().__init__(reason.value)
        self.reason = reason


class MetricsProvider(Protocol):
    async def read_metrics(self, published: PublicationProof) -> ProviderSnapshot: ...
