from collections.abc import Mapping

from sqlalchemy.exc import SQLAlchemyError

from aelev_media_engine.adapters.threads import transport
from aelev_media_engine.adapters.threads.publisher import ThreadsPublisher
from aelev_media_engine.analytics.contracts import (
    Metric,
    MetricsUnavailable,
    ProviderSnapshot,
    PublicationProof,
    Reading,
    Unavailable,
)
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.credentials import CredentialUnavailable
from aelev_media_engine.security.egress import ExternalRequestError

_FIELDS = {
    Metric.IMPRESSIONS: "views",
    Metric.REACTIONS: "likes",
    Metric.COMMENTS: "replies",
    Metric.SHARES: "reposts",
}


class ThreadsMetrics:
    def __init__(self, publishers: Mapping[str, ThreadsPublisher]) -> None:
        self.publishers = publishers

    async def read_metrics(self, published: PublicationProof) -> ProviderSnapshot:
        publisher = self.publishers.get(published.credential_ref)
        post = transport.identifier(published.provider_post_id)
        if (
            publisher is None
            or publisher.account.account_url != published.destination_url
            or post is None
            or published.provider_reference != f"threads:v1:{published.attempt_id}:post:{post}"
        ):
            raise MetricsUnavailable(Unavailable.UNVERIFIED_LINK)
        counters = await read_insights(publisher, post, ",".join(_FIELDS.values()))
        return ProviderSnapshot(
            provider_reference=published.provider_reference,
            provider_post_id=post,
            destination_url=published.destination_url,
            source="threads.insights",
            measured_at=utc_now(),
            metrics={
                metric: counters.get(name, Reading(reason=Unavailable.NOT_REPORTED))
                for metric, name in _FIELDS.items()
            },
        )


async def subscribers(publisher: ThreadsPublisher) -> int | None:
    try:
        counters = await read_insights(publisher, publisher.account.user_id, "followers_count")
    except MetricsUnavailable:
        return None
    reading = counters.get("followers_count")
    return reading.value if reading is not None else None


async def read_insights(
    publisher: ThreadsPublisher, resource: str, metrics: str
) -> dict[str, Reading]:
    try:
        token = await publisher.authorized_token()
        response = await transport.request(
            transport.VERSION + f"/{resource}/insights", token=token, params={"metric": metrics}
        )
    except CredentialUnavailable:
        raise MetricsUnavailable(Unavailable.ACCESS_DENIED) from None
    except (ExternalRequestError, SQLAlchemyError):
        raise MetricsUnavailable(Unavailable.TEMPORARILY_UNAVAILABLE) from None
    if response.status_code in (400, 401, 403):
        raise MetricsUnavailable(Unavailable.ACCESS_DENIED)
    if response.status_code == 404:
        raise MetricsUnavailable(Unavailable.NOT_REPORTED)
    if response.status_code != 200:
        raise MetricsUnavailable(Unavailable.TEMPORARILY_UNAVAILABLE)
    data = transport.json_object(response).get("data")
    readings: dict[str, Reading] = {}
    for metric in data if isinstance(data, list) else ():
        if not isinstance(metric, dict) or not isinstance(name := metric.get("name"), str):
            continue
        values = metric.get("values")
        total = metric.get("total_value")
        if isinstance(values, list) and len(values) == 1 and isinstance(values[0], dict):
            value = values[0].get("value")
        elif isinstance(total, dict):
            value = total.get("value")
        else:
            continue
        if type(value) is int and 0 <= value < 2**63:
            readings[name] = Reading(value=value, basis=name)
    return readings
