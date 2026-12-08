import json
from collections.abc import Mapping

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.x.account import X_ORIGIN, XAccount, access_reference
from aelev_media_engine.adapters.x.transport import valid_id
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
from aelev_media_engine.security.egress import ExternalRequestError, request_external


def _counter(metrics: dict[str, object], field: str) -> Reading:
    value = metrics.get(field)
    if type(value) is int and 0 <= value < 2**63:
        return Reading(value=value, basis=field)
    return Reading(reason=Unavailable.NOT_REPORTED)


class XMetrics:
    def __init__(
        self,
        accounts: Mapping[str, XAccount],
        vault: CredentialVault,
        sessions: async_sessionmaker[AsyncSession],
    ) -> None:
        self.accounts = accounts
        self.vault = vault
        self.sessions = sessions

    async def _read(self, account: XAccount, path: str) -> dict[str, object]:
        try:
            reference = await access_reference(account, self.vault, self.sessions)
            result = await request_external(
                account.scope,
                X_ORIGIN + path,
                reference,
                vault=self.vault,
                credential_sessions=self.sessions,
                allowed_origins={X_ORIGIN},
                allowed_content_types={"application/json"},
                max_body_bytes=131_072,
                max_redirects=0,
            )
        except CredentialUnavailable:
            raise MetricsUnavailable(Unavailable.ACCESS_DENIED) from None
        except (ExternalRequestError, SQLAlchemyError, OSError, TimeoutError):
            raise MetricsUnavailable(Unavailable.TEMPORARILY_UNAVAILABLE) from None
        if result.status_code in (401, 402, 403):
            raise MetricsUnavailable(Unavailable.ACCESS_DENIED)
        if result.status_code == 404:
            raise MetricsUnavailable(Unavailable.NOT_REPORTED)
        if result.status_code != 200:
            raise MetricsUnavailable(Unavailable.TEMPORARILY_UNAVAILABLE)
        try:
            data = json.loads(result.body)["data"]
        except (TypeError, ValueError, KeyError):
            raise MetricsUnavailable(Unavailable.NOT_REPORTED) from None
        if not isinstance(data, dict):
            raise MetricsUnavailable(Unavailable.NOT_REPORTED)
        return data

    async def subscribers(self, account: XAccount) -> int | None:
        try:
            data = await self._read(
                account, f"/2/users/{account.user_id}?user.fields=public_metrics"
            )
        except MetricsUnavailable:
            return None
        metrics = data.get("public_metrics")
        if data.get("id") != account.user_id or not isinstance(metrics, dict):
            return None
        return _counter(metrics, "followers_count").value

    async def read_metrics(self, published: PublicationProof) -> ProviderSnapshot:
        account = self.accounts.get(published.credential_ref)
        post_id = published.provider_post_id
        if (
            account is None
            or account.account_url != published.destination_url
            or not valid_id(post_id)
            or not published.provider_reference.startswith(
                f"x:v1:{published.attempt_id}:{post_id}:"
            )
        ):
            raise MetricsUnavailable(Unavailable.UNVERIFIED_LINK)
        data = await self._read(
            account, f"/2/tweets/{post_id}?tweet.fields=author_id,public_metrics"
        )
        if data.get("id") != post_id or data.get("author_id") != account.user_id:
            raise MetricsUnavailable(Unavailable.UNVERIFIED_LINK)
        metrics = data.get("public_metrics")
        if not isinstance(metrics, dict):
            raise MetricsUnavailable(Unavailable.NOT_REPORTED)
        return ProviderSnapshot(
            provider_reference=published.provider_reference,
            provider_post_id=post_id,
            destination_url=account.account_url,
            source="x.public_metrics",
            measured_at=utc_now(),
            metrics={
                Metric.IMPRESSIONS: _counter(metrics, "impression_count"),
                Metric.REACTIONS: _counter(metrics, "like_count"),
                Metric.COMMENTS: _counter(metrics, "reply_count"),
                Metric.SHARES: _counter(metrics, "retweet_count"),
            },
        )
