from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import SecretStr

from aelev_media_engine.adapters.facebook import metrics
from aelev_media_engine.adapters.facebook.account import FacebookAccount
from aelev_media_engine.adapters.facebook.metrics import FacebookMetrics
from aelev_media_engine.adapters.facebook.transport import FacebookGraphError
from aelev_media_engine.analytics.contracts import (
    Metric,
    MetricsUnavailable,
    PublicationProof,
    Unavailable,
)
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.credentials import CredentialUnavailable


@pytest.fixture
def account() -> FacebookAccount:
    return FacebookAccount(uuid4(), "https://www.facebook.com/engineeringnews", "123456789")


@pytest.fixture
def proof(account: FacebookAccount) -> PublicationProof:
    attempt = uuid4()
    post_id = f"{account.page_id}_123456780"
    return PublicationProof(
        attempt_id=attempt,
        route_id=uuid4(),
        destination_id=uuid4(),
        destination_url=account.page_url,
        language=Language.EN,
        provider_reference=f"facebook:v1:{attempt}:{post_id}:-",
        provider_post_id=post_id,
        source_url=None,
        confirmed_at=utc_now(),
        credential_ref=str(account.credential_id),
    )


@pytest.fixture
def client(account: FacebookAccount) -> tuple[FacebookMetrics, MagicMock, MagicMock]:
    vault = MagicMock()
    vault.resolve = AsyncMock(return_value=SecretStr("fixture-token"))
    sessions = MagicMock()
    reader = FacebookMetrics({str(account.credential_id): account}, vault, sessions)
    return reader, vault, sessions


async def test_reads_only_counters_from_the_confirmed_post(
    account: FacebookAccount,
    proof: PublicationProof,
    client: tuple[FacebookMetrics, MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader, vault, sessions = client
    graph = AsyncMock(
        return_value={
            "id": proof.provider_post_id,
            "from": {"id": account.page_id},
            "reactions": {"summary": {"total_count": 0}},
            "comments": {"summary": {"total_count": 3}},
            "shares": {"count": 2},
        }
    )
    monkeypatch.setattr(metrics, "facebook_graph", graph)
    result = await reader.read_metrics(proof)
    assert result.provider_reference == proof.provider_reference
    assert result.provider_post_id == proof.provider_post_id
    assert result.destination_url == account.page_url
    assert result.source == "facebook.page_post"
    assert {key: value.value for key, value in result.metrics.items()} == {
        Metric.REACTIONS: 0,
        Metric.COMMENTS: 3,
        Metric.SHARES: 2,
    }
    vault.resolve.assert_awaited_once_with(
        sessions.return_value.__aenter__.return_value, account.credential_id, account.scope
    )
    assert graph.await_args is not None
    assert graph.await_args.args[:2] == ("GET", "/" + str(proof.provider_post_id))
    fields = graph.await_args.kwargs["params"]["fields"]
    assert all(field in fields for field in ("from{id}", "reactions", "comments", "shares"))


async def test_missing_and_invalid_counts_are_unavailable(
    account: FacebookAccount,
    proof: PublicationProof,
    client: tuple[FacebookMetrics, MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = AsyncMock(
        return_value={
            "id": proof.provider_post_id,
            "from": {"id": account.page_id},
            "reactions": {"summary": {"total_count": False}},
            "shares": {"count": -1},
        }
    )
    monkeypatch.setattr(metrics, "facebook_graph", graph)
    result = await client[0].read_metrics(proof)
    assert all(
        value.value is None and value.reason is Unavailable.NOT_REPORTED
        for value in result.metrics.values()
    )


async def test_rejects_proof_for_other_attempt_account_or_author(
    proof: PublicationProof,
    client: tuple[FacebookMetrics, MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = AsyncMock(return_value={"id": proof.provider_post_id, "from": {"id": "999999999"}})
    monkeypatch.setattr(metrics, "facebook_graph", graph)
    for mismatched in (
        replace(proof, attempt_id=uuid4()),
        replace(proof, credential_ref=str(uuid4())),
        replace(proof, destination_url="https://www.facebook.com/OtherPage"),
        replace(proof, provider_post_id="999999999_123456780"),
    ):
        with pytest.raises(MetricsUnavailable) as error:
            await client[0].read_metrics(mismatched)
        assert error.value.reason is Unavailable.UNVERIFIED_LINK
    graph.assert_not_awaited()

    with pytest.raises(MetricsUnavailable) as error:
        await client[0].read_metrics(proof)
    assert error.value.reason is Unavailable.UNVERIFIED_LINK
    graph.assert_awaited_once()


@pytest.mark.parametrize(
    ("status", "code", "reason"),
    [
        (400, 190, Unavailable.ACCESS_DENIED),
        (400, 214, Unavailable.ACCESS_DENIED),
        (403, None, Unavailable.ACCESS_DENIED),
        (404, None, Unavailable.NOT_REPORTED),
        (429, None, Unavailable.TEMPORARILY_UNAVAILABLE),
    ],
)
async def test_graph_failure_reports_its_availability(
    proof: PublicationProof,
    client: tuple[FacebookMetrics, MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    code: int | None,
    reason: Unavailable,
) -> None:
    graph = AsyncMock(side_effect=FacebookGraphError(status, code=code))
    monkeypatch.setattr(metrics, "facebook_graph", graph)
    with pytest.raises(MetricsUnavailable) as error:
        await client[0].read_metrics(proof)
    assert error.value.reason is reason


async def test_audience_uses_page_identity_from_token(
    account: FacebookAccount,
    client: tuple[FacebookMetrics, MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader, vault, _sessions = client
    graph = AsyncMock(return_value={"id": account.page_id, "followers_count": 0})
    monkeypatch.setattr(metrics, "facebook_graph", graph)
    assert await reader.read_followers(account) == 0
    graph.assert_awaited_once_with(
        "GET", "/me", SecretStr("fixture-token"), params={"fields": "id,followers_count"}
    )
    graph.return_value = {"id": "999999999", "followers_count": 7}
    assert await reader.read_followers(account) is None
    vault.resolve.side_effect = CredentialUnavailable()
    assert await reader.read_followers(account) is None
    assert graph.await_count == 2
