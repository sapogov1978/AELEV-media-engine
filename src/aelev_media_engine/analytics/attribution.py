from aelev_media_engine.analytics.contracts import (
    Metric,
    ProviderSnapshot,
    PublicationProof,
    Reading,
    Unavailable,
)
from aelev_media_engine.analytics.models import MetricSnapshot


def publication_clicks(
    snapshot: ProviderSnapshot, published: PublicationProof
) -> tuple[Reading, str | None]:
    if snapshot.link_clicks is None:
        reading = snapshot.metrics.get(Metric.CLICKS)
        if reading is None:
            return Reading(reason=Unavailable.NOT_REPORTED), None
        if reading.value is not None:
            return Reading(reason=Unavailable.UNVERIFIED_LINK), None
        return reading, None
    clicks = snapshot.link_clicks
    if clicks.url != published.source_url:
        return Reading(reason=Unavailable.UNVERIFIED_LINK), None
    return Reading(value=clicks.value, basis=clicks.basis), clicks.url


def snapshot_metrics(
    snapshot: MetricSnapshot, source_url: str | None
) -> tuple[dict[Metric, Reading], str | None]:
    readings = {
        metric: Reading.model_validate(snapshot.metrics[metric.value])
        for metric in Metric
        if metric.value in snapshot.metrics
    }
    clicks = readings.get(Metric.CLICKS)
    if clicks is None or clicks.value is None:
        return readings, None
    if snapshot.click_url is None or snapshot.click_url != source_url:
        readings[Metric.CLICKS] = Reading(reason=Unavailable.UNVERIFIED_LINK)
        return readings, None
    return readings, snapshot.click_url
