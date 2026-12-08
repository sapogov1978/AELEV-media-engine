import json
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from aelev_media_engine.adapters.x import metrics
from aelev_media_engine.adapters.x.account import X_ORIGIN, XAccount
from aelev_media_engine.adapters.x.metrics import XMetrics
from aelev_media_engine.analytics.contracts import (
    Metric,
    MetricsUnavailable,
    PublicationProof,
    Unavailable,
)
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.egress import CredentialReference, ExternalResponse


@pytest.fixture
def account() -> XAccount:
    return XAccount(uuid4(), "https://x.com/reporter", "69", uuid4(), "v1:" + "6" * 64)


@pytest.fixture
def proof(account: XAccount) -> PublicationProof:
    attempt = uuid4()
    return PublicationProof(
        attempt,
        uuid4(),
        uuid4(),
        account.account_url,
        Language.EN,
        f"x:v1:{attempt}:90:-",
        "90",
        None,
        utc_now(),
        str(account.credential_id),
    )


@pytest.fixture
def reader(account: XAccount, monkeypatch: pytest.MonkeyPatch) -> XMetrics:
    monkeypatch.setattr(
        metrics,
        "access_reference",
        AsyncMock(
            return_value=CredentialReference(
                account.credential_id, account.scope, X_ORIGIN, b"revision"
            )
        ),
    )
    return XMetrics({str(account.credential_id): account}, Mock(), Mock())


def _wire(monkeypatch: pytest.MonkeyPatch, data: dict[str, object], status: int = 200) -> AsyncMock:
    get = AsyncMock(
        return_value=ExternalResponse(
            status, "application/json", {}, json.dumps({"data": data}).encode(), X_ORIGIN
        )
    )
    monkeypatch.setattr(metrics, "request_external", get)
    return get


async def test_public_metrics_are_linked_to_author_and_post(
    reader: XMetrics, proof: PublicationProof, monkeypatch: pytest.MonkeyPatch
) -> None:
    data: dict[str, object] = {
        "id": "90",
        "author_id": "69",
        "public_metrics": {"impression_count": 0, "like_count": 3, "reply_count": False},
    }
    get = _wire(monkeypatch, data)
    result = await reader.read_metrics(proof)
    assert result.metrics[Metric.IMPRESSIONS].value == 0
    assert result.metrics[Metric.REACTIONS].value == 3
    assert result.metrics[Metric.COMMENTS].reason is Unavailable.NOT_REPORTED
    assert result.metrics[Metric.SHARES].reason is Unavailable.NOT_REPORTED
    assert Metric.CLICKS not in result.metrics and Metric.REACH not in result.metrics
    assert get.await_args is not None
    assert get.await_args.args[1] == X_ORIGIN + "/2/tweets/90?tweet.fields=author_id,public_metrics"
    assert get.await_args.kwargs["max_redirects"] == 0
    _wire(monkeypatch, {**data, "author_id": "70"})
    with pytest.raises(MetricsUnavailable) as error:
        await reader.read_metrics(proof)
    assert error.value.reason is Unavailable.UNVERIFIED_LINK


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (401, Unavailable.ACCESS_DENIED),
        (402, Unavailable.ACCESS_DENIED),
        (404, Unavailable.NOT_REPORTED),
        (429, Unavailable.TEMPORARILY_UNAVAILABLE),
    ],
)
async def test_unavailable_metrics_are_not_zero(
    reader: XMetrics,
    proof: PublicationProof,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    reason: Unavailable,
) -> None:
    _wire(monkeypatch, {}, status)
    with pytest.raises(MetricsUnavailable) as error:
        await reader.read_metrics(proof)
    assert error.value.reason is reason


async def test_audience_uses_verified_user_id(
    reader: XMetrics, account: XAccount, monkeypatch: pytest.MonkeyPatch
) -> None:
    get = _wire(monkeypatch, {"id": account.user_id, "public_metrics": {"followers_count": 0}})
    assert await reader.subscribers(account) == 0
    assert get.await_args is not None
    assert get.await_args.args[1] == X_ORIGIN + "/2/users/69?user.fields=public_metrics"
    _wire(monkeypatch, {"id": "70", "public_metrics": {"followers_count": 200}})
    assert await reader.subscribers(account) is None
