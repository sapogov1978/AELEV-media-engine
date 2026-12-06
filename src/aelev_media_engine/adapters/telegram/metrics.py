from aelev_media_engine.adapters.telegram.address import canonical_telegram_channel_url
from aelev_media_engine.adapters.telegram.post import read_telegram_post
from aelev_media_engine.adapters.telegram.publisher import telegram_publication_receipt
from aelev_media_engine.analytics.contracts import (
    Metric,
    MetricsUnavailable,
    ProviderSnapshot,
    PublicationProof,
    Reading,
    Unavailable,
)
from aelev_media_engine.jobs import utc_now


class TelegramPublicMetrics:
    async def read_metrics(self, published: PublicationProof) -> ProviderSnapshot:
        channel = canonical_telegram_channel_url(published.destination_url)
        receipt = telegram_publication_receipt(published.attempt_id, published.provider_reference)
        if channel is None or receipt is None or str(receipt[0]) != published.provider_post_id:
            raise MetricsUnavailable(Unavailable.NOT_REPORTED)

        message_id, published_at = receipt
        post = await read_telegram_post(channel.rsplit("/", 1)[1], message_id)
        if post is None:
            raise MetricsUnavailable(Unavailable.TEMPORARILY_UNAVAILABLE)
        if post.published_at != published_at:
            raise MetricsUnavailable(Unavailable.NOT_REPORTED)

        views = Reading(reason=Unavailable.NOT_REPORTED)
        if post.views is not None:
            basis = "post_views_rounded" if post.views_rounded else "post_views"
            views = Reading(value=post.views, basis=basis)
        return ProviderSnapshot(
            provider_reference=published.provider_reference,
            provider_post_id=published.provider_post_id,
            destination_url=published.destination_url,
            measured_at=utc_now(),
            source="telegram.public_post",
            metrics={Metric.VIEWS: views},
        )
