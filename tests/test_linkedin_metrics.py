import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote
from uuid import uuid4

import pytest
from pydantic import SecretStr

from aelev_media_engine.adapters.linkedin import metrics
from aelev_media_engine.adapters.linkedin.account import LinkedInAccount
from aelev_media_engine.adapters.linkedin.metrics import LinkedInMetrics
from aelev_media_engine.analytics.contracts import (
    Metric,
    MetricsUnavailable,
    PublicationProof,
    Unavailable,
)
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.credentials import CredentialUnavailable
from aelev_media_engine.security.egress import ExternalResponse

_TOKEN = SecretStr("fixture-linkedin-organization-token")
_ORG_URL = "https://www.linkedin.com/company/engineering-news"
_STATS_PATH = (
    "/rest/organizationalEntityShareStatistics?q=organizationalEntity"
    "&organizationalEntity=urn%3Ali%3Aorganization%3A123"
)


@pytest.fixture
def account() -> LinkedInAccount:
    return LinkedInAccount(uuid4(), _ORG_URL, "123")


def _proof(account: LinkedInAccount, identity: str = "share") -> PublicationProof:
    attempt = uuid4()
    post_id = f"urn:li:{identity}:54321"
    return PublicationProof(
        attempt_id=attempt,
        route_id=uuid4(),
        destination_id=uuid4(),
        destination_url=account.organization_url,
        language=Language.EN,
        provider_reference=f"linkedin:v1:{attempt}:{post_id}|-",
        provider_post_id=post_id,
        source_url="https://example.test/story",
        confirmed_at=utc_now(),
        credential_ref=str(account.credential_id),
    )


@pytest.fixture
def client(account: LinkedInAccount) -> tuple[LinkedInMetrics, MagicMock, MagicMock]:
    vault = MagicMock()
    vault.resolve = AsyncMock(return_value=_TOKEN)
    sessions = MagicMock()
    client = LinkedInMetrics({str(account.credential_id): account}, vault, sessions)
    return client, vault, sessions


def _response(data: object, *, status: int = 200) -> ExternalResponse:
    return ExternalResponse(
        status, "application/json", {}, json.dumps(data).encode(), "https://api.linkedin.com"
    )


@pytest.mark.parametrize("kind", ["share", "ugcPost"])
async def test_reads_organic_counts_for_verified_organization_post(
    account: LinkedInAccount,
    client: tuple[LinkedInMetrics, MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    proof = _proof(account, kind)
    request = AsyncMock(
        return_value=_response(
            {
                "elements": [
                    {
                        "organizationalEntity": account.author,
                        kind: proof.provider_post_id,
                        "totalShareStatistics": {
                            "impressionCount": 300,
                            "uniqueImpressionsCount": 199,
                            "likeCount": -1,
                            "commentCount": 0,
                            "shareCount": False,
                            "clickCount": 6,
                        },
                    }
                ]
            }
        )
    )
    monkeypatch.setattr(metrics, "linkedin_request", request)
    reader, vault, sessions = client
    snapshot = await reader.read_metrics(proof)

    assert snapshot.provider_reference == proof.provider_reference
    assert snapshot.provider_post_id == proof.provider_post_id
    assert snapshot.destination_url == account.organization_url
    assert snapshot.metrics[Metric.IMPRESSIONS].value == 300
    assert snapshot.metrics[Metric.REACH].value == 199
    assert snapshot.metrics[Metric.REACTIONS].reason is Unavailable.NOT_REPORTED
    assert snapshot.metrics[Metric.COMMENTS].value == 0
    assert snapshot.metrics[Metric.SHARES].reason is Unavailable.NOT_REPORTED
    assert snapshot.metrics[Metric.CLICKS].value == 6
    assert snapshot.link_clicks is None
    vault.resolve.assert_awaited_once_with(
        sessions.return_value.__aenter__.return_value, account.credential_id, account.scope
    )
    post_urn = quote(f"urn:li:{kind}:54321", safe="")
    path = f"&shares=List({post_urn})" if kind == "share" else f"&ugcPosts%5B0%5D={post_urn}"
    request.assert_awaited_once_with("GET", _STATS_PATH + path, _TOKEN)


async def test_rejects_mismatched_proofs_and_results(
    account: LinkedInAccount,
    client: tuple[LinkedInMetrics, MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proof = _proof(account)
    request = AsyncMock()
    monkeypatch.setattr(metrics, "linkedin_request", request)
    reader, _, _ = client
    for mismatched in (
        replace(proof, attempt_id=uuid4()),
        replace(proof, credential_ref=str(uuid4())),
        replace(proof, destination_url=f"{account.organization_url}-other"),
        replace(proof, provider_post_id="urn:li:share:12345"),
    ):
        with pytest.raises(MetricsUnavailable) as error:
            await reader.read_metrics(mismatched)
        assert error.value.reason is Unavailable.UNVERIFIED_LINK
    request.assert_not_awaited()

    correct = {
        "organizationalEntity": account.author,
        "share": proof.provider_post_id,
        "totalShareStatistics": {"impressionCount": 300},
    }
    for elements in (
        [{**correct, "organizationalEntity": "urn:li:organization:321"}],
        [{**correct, "share": "urn:li:share:12345"}],
        [correct, correct],
    ):
        request.return_value = _response({"elements": elements})
        with pytest.raises(MetricsUnavailable) as error:
            await reader.read_metrics(proof)
        assert error.value.reason is Unavailable.UNVERIFIED_LINK


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (200, Unavailable.NOT_REPORTED),
        (401, Unavailable.ACCESS_DENIED),
        (403, Unavailable.ACCESS_DENIED),
        (404, Unavailable.NOT_REPORTED),
        (429, Unavailable.TEMPORARILY_UNAVAILABLE),
    ],
)
async def test_missing_or_rejected_metrics_remain_unavailable(
    account: LinkedInAccount,
    client: tuple[LinkedInMetrics, MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    reason: Unavailable,
) -> None:
    monkeypatch.setattr(
        metrics,
        "linkedin_request",
        AsyncMock(return_value=_response({"elements": []}, status=status)),
    )
    with pytest.raises(MetricsUnavailable) as error:
        await client[0].read_metrics(_proof(account))
    assert error.value.reason is reason


async def test_followers_use_the_configured_organization(
    account: LinkedInAccount,
    client: tuple[LinkedInMetrics, MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader, vault, sessions = client
    request = AsyncMock(return_value=_response({"firstDegreeSize": 0}))
    monkeypatch.setattr(metrics, "linkedin_request", request)
    assert await reader.read_followers(account) == 0
    vault.resolve.assert_awaited_once_with(
        sessions.return_value.__aenter__.return_value, account.credential_id, account.scope
    )
    request.assert_awaited_once_with(
        "GET",
        "/rest/networkSizes/urn:li:organization:123?edgeType=COMPANY_FOLLOWED_BY_MEMBER",
        _TOKEN,
    )
    request.return_value = _response({"firstDegreeSize": True})
    assert await reader.read_followers(account) is None
    vault.resolve.side_effect = CredentialUnavailable()
    assert await reader.read_followers(account) is None
    assert request.await_count == 2


async def test_expired_statistics_do_not_consume_an_api_request(
    account: LinkedInAccount,
    client: tuple[LinkedInMetrics, MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = AsyncMock()
    monkeypatch.setattr(metrics, "linkedin_request", request)
    proof = replace(_proof(account), confirmed_at=utc_now() - timedelta(days=367))
    with pytest.raises(MetricsUnavailable) as error:
        await client[0].read_metrics(proof)
    assert error.value.reason is Unavailable.NOT_REPORTED
    request.assert_not_awaited()
