from collections.abc import Mapping

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.facebook.account import FacebookAccount
from aelev_media_engine.adapters.facebook.publisher import facebook_publication_receipt
from aelev_media_engine.adapters.facebook.transport import FacebookGraphError, facebook_graph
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

_POST_FIELDS = (
    "id,from{id},reactions.limit(0).summary(total_count),comments.limit(0).summary(true),shares"
)
_ACCESS_ERRORS = {3, 10, 102, 190}


def _field(value: object, name: str) -> object:
    return value.get(name) if isinstance(value, dict) else None


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def _reading(value: object, basis: str) -> Reading:
    count = _count(value)
    if count is None:
        return Reading(reason=Unavailable.NOT_REPORTED)
    return Reading(value=count, basis=basis)


class FacebookMetrics:
    def __init__(
        self,
        accounts: Mapping[str, FacebookAccount],
        vault: CredentialVault,
        sessions: async_sessionmaker[AsyncSession],
    ) -> None:
        self._accounts = accounts
        self._vault = vault
        self._sessions = sessions

    async def _read(self, account: FacebookAccount, path: str, fields: str) -> Mapping[str, object]:
        try:
            async with self._sessions() as session:
                token = await self._vault.resolve(session, account.credential_id, account.scope)
            return await facebook_graph("GET", path, token, params={"fields": fields})
        except CredentialUnavailable:
            raise MetricsUnavailable(Unavailable.ACCESS_DENIED) from None
        except (ExternalRequestError, SQLAlchemyError):
            raise MetricsUnavailable(Unavailable.TEMPORARILY_UNAVAILABLE) from None
        except FacebookGraphError as error:
            if (
                error.status_code in (401, 403)
                or error.code in _ACCESS_ERRORS
                or error.code is not None
                and 200 <= error.code < 300
            ):
                reason = Unavailable.ACCESS_DENIED
            elif error.status_code == 404:
                reason = Unavailable.NOT_REPORTED
            else:
                reason = Unavailable.TEMPORARILY_UNAVAILABLE
            raise MetricsUnavailable(reason) from None

    async def read_followers(self, account: FacebookAccount) -> int | None:
        try:
            data = await self._read(account, "/me", "id,followers_count")
        except MetricsUnavailable:
            return None
        if data.get("id") != account.page_id:
            return None
        return _count(data.get("followers_count"))

    async def read_metrics(self, published: PublicationProof) -> ProviderSnapshot:
        account = self._accounts.get(published.credential_ref)
        receipt = facebook_publication_receipt(published.attempt_id, published.provider_reference)
        if (
            account is None
            or account.page_url != published.destination_url
            or receipt is None
            or receipt[0] != published.provider_post_id
            or not receipt[0].startswith(account.page_id + "_")
        ):
            raise MetricsUnavailable(Unavailable.UNVERIFIED_LINK)

        post_id = receipt[0]
        data = await self._read(account, f"/{post_id}", _POST_FIELDS)
        if data.get("id") != post_id or _field(data.get("from"), "id") != account.page_id:
            raise MetricsUnavailable(Unavailable.UNVERIFIED_LINK)

        reactions = _field(data.get("reactions"), "summary")
        comments = _field(data.get("comments"), "summary")
        return ProviderSnapshot(
            provider_reference=published.provider_reference,
            provider_post_id=post_id,
            destination_url=account.page_url,
            measured_at=utc_now(),
            source="facebook.page_post",
            metrics={
                Metric.REACTIONS: _reading(
                    _field(reactions, "total_count"), "reactions_total_count"
                ),
                Metric.COMMENTS: _reading(_field(comments, "total_count"), "comments_total_count"),
                Metric.SHARES: _reading(_field(data.get("shares"), "count"), "shares_count"),
            },
        )
