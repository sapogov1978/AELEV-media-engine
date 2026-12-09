from collections.abc import Sequence

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.whatsapp.account import WhatsAppAccount
from aelev_media_engine.adapters.whatsapp.publisher import receipt_message_id
from aelev_media_engine.adapters.whatsapp.transport import find_newsletter_message
from aelev_media_engine.analytics.contracts import (
    Metric,
    MetricsUnavailable,
    ProviderSnapshot,
    PublicationProof,
    Reading,
    Unavailable,
)
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault
from aelev_media_engine.security.egress import ExternalRequestError


def _reactions(message: dict[str, object]) -> Reading:
    groups = message.get("reactions")
    if not isinstance(groups, list):
        return Reading(reason=Unavailable.NOT_REPORTED)
    total = 0
    for group in groups:
        count = group.get("count") if isinstance(group, dict) else None
        if type(count) is not int or count < 0:
            return Reading(reason=Unavailable.NOT_REPORTED)
        total += count
    if total >= 2**63:
        return Reading(reason=Unavailable.NOT_REPORTED)
    return Reading(value=total, basis="whatsapp_reactions")


class WhatsAppMetrics:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        accounts: Sequence[WhatsAppAccount],
        *,
        vault: CredentialVault,
    ) -> None:
        self._accounts = {account.credential_ref: account for account in accounts}
        self._sessions = sessions
        self._vault = vault

    async def read_metrics(self, published: PublicationProof) -> ProviderSnapshot:
        account = self._accounts.get(published.credential_ref)
        post_id = published.provider_post_id
        if account is None or account.destination_url != published.destination_url or not post_id:
            raise MetricsUnavailable(Unavailable.UNVERIFIED_LINK)
        reference = published.provider_reference
        if receipt_message_id(reference, published.attempt_id, account.newsletter_id) != post_id:
            raise MetricsUnavailable(Unavailable.UNVERIFIED_LINK)
        try:
            async with self._sessions() as session:
                token = await self._vault.resolve(session, account.credential_id, account.scope)
            message = await find_newsletter_message(token, account.newsletter_id, post_id)
        except CredentialUnavailable:
            raise MetricsUnavailable(Unavailable.ACCESS_DENIED) from None
        except ExternalRequestError as error:
            if error.code == "credential_unavailable":
                raise MetricsUnavailable(Unavailable.ACCESS_DENIED) from None
            raise MetricsUnavailable(Unavailable.TEMPORARILY_UNAVAILABLE) from None
        except (SQLAlchemyError, OSError, TimeoutError):
            raise MetricsUnavailable(Unavailable.TEMPORARILY_UNAVAILABLE) from None
        if message is None:
            raise MetricsUnavailable(Unavailable.NOT_REPORTED)
        return ProviderSnapshot(
            provider_reference=reference,
            provider_post_id=post_id,
            destination_url=account.destination_url,
            source="whatsapp.channel_post",
            measured_at=utc_now(),
            metrics={Metric.REACTIONS: _reactions(message)},
        )
