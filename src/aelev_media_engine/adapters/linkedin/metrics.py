import json
from collections.abc import Mapping
from datetime import timedelta
from urllib.parse import quote

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.linkedin.account import LinkedInAccount
from aelev_media_engine.adapters.linkedin.publisher import linkedin_publication_receipt
from aelev_media_engine.adapters.linkedin.transport import linkedin_request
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

_FIELDS = {
    Metric.IMPRESSIONS: ("impressionCount", "organic_impression_count"),
    Metric.REACH: ("uniqueImpressionsCount", "organic_unique_impression_count"),
    Metric.REACTIONS: ("likeCount", "organic_like_count"),
    Metric.COMMENTS: ("commentCount", "organic_comment_count"),
    Metric.SHARES: ("shareCount", "organic_share_count"),
    Metric.CLICKS: ("clickCount", "organic_post_click_count"),
}


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def _reading(value: object, basis: str) -> Reading:
    count = _count(value)
    if count is None:
        return Reading(reason=Unavailable.NOT_REPORTED)
    return Reading(value=count, basis=basis)


class LinkedInMetrics:
    def __init__(
        self,
        accounts: Mapping[str, LinkedInAccount],
        vault: CredentialVault,
        sessions: async_sessionmaker[AsyncSession],
    ) -> None:
        self._accounts = accounts
        self._vault = vault
        self._sessions = sessions

    async def _read(self, account: LinkedInAccount, path: str) -> dict[str, object]:
        try:
            async with self._sessions() as session:
                token = await self._vault.resolve(session, account.credential_id, account.scope)
            response = await linkedin_request("GET", path, token)
        except CredentialUnavailable:
            raise MetricsUnavailable(Unavailable.ACCESS_DENIED) from None
        except (ExternalRequestError, SQLAlchemyError, OSError, TimeoutError):
            raise MetricsUnavailable(Unavailable.TEMPORARILY_UNAVAILABLE) from None
        if response.status_code in (401, 402, 403):
            raise MetricsUnavailable(Unavailable.ACCESS_DENIED)
        if response.status_code == 404:
            raise MetricsUnavailable(Unavailable.NOT_REPORTED)
        if response.status_code != 200:
            raise MetricsUnavailable(Unavailable.TEMPORARILY_UNAVAILABLE)
        try:
            data = json.loads(response.body)
        except (ValueError, RecursionError):
            raise MetricsUnavailable(Unavailable.NOT_REPORTED) from None
        if not isinstance(data, dict):
            raise MetricsUnavailable(Unavailable.NOT_REPORTED)
        return data

    async def read_followers(self, account: LinkedInAccount) -> int | None:
        path = f"/rest/networkSizes/{account.author}?edgeType=COMPANY_FOLLOWED_BY_MEMBER"
        try:
            data = await self._read(account, path)
        except MetricsUnavailable:
            return None
        return _count(data.get("firstDegreeSize"))

    async def read_metrics(self, published: PublicationProof) -> ProviderSnapshot:
        account = self._accounts.get(published.credential_ref)
        receipt = linkedin_publication_receipt(published.attempt_id, published.provider_reference)
        if (
            account is None
            or account.organization_url != published.destination_url
            or receipt is None
            or receipt[0] != published.provider_post_id
        ):
            raise MetricsUnavailable(Unavailable.UNVERIFIED_LINK)
        if utc_now() - published.confirmed_at > timedelta(days=366):
            raise MetricsUnavailable(Unavailable.NOT_REPORTED)

        post_id = receipt[0]
        urn = quote(post_id, safe="")
        if post_id.startswith("urn:li:share:"):
            field, query = "share", f"shares=List({urn})"
        else:
            field, query = "ugcPost", f"ugcPosts%5B0%5D={urn}"
        organization = quote(account.author, safe="")
        path = (
            "/rest/organizationalEntityShareStatistics?q=organizationalEntity"
            f"&organizationalEntity={organization}&{query}"
        )
        result = await self._read(account, path)
        elements = result.get("elements")
        if not isinstance(elements, list) or not elements:
            raise MetricsUnavailable(Unavailable.NOT_REPORTED)
        if len(elements) != 1 or not isinstance(elements[0], dict):
            raise MetricsUnavailable(Unavailable.UNVERIFIED_LINK)
        item = elements[0]
        if item.get("organizationalEntity") != account.author or item.get(field) != post_id:
            raise MetricsUnavailable(Unavailable.UNVERIFIED_LINK)

        stats = item.get("totalShareStatistics")
        if not isinstance(stats, dict):
            raise MetricsUnavailable(Unavailable.NOT_REPORTED)
        return ProviderSnapshot(
            provider_reference=published.provider_reference,
            provider_post_id=post_id,
            destination_url=account.organization_url,
            measured_at=utc_now(),
            source="linkedin.organization_share_statistics",
            metrics={
                metric: _reading(stats.get(name), basis)
                for metric, (name, basis) in _FIELDS.items()
            },
        )
