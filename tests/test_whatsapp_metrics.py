from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker

from aelev_media_engine.adapters.whatsapp import metrics
from aelev_media_engine.adapters.whatsapp.account import WhatsAppAccount
from aelev_media_engine.analytics.contracts import (
    Metric,
    MetricsUnavailable,
    PublicationProof,
    Unavailable,
)
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.credentials import CredentialVault
from aelev_media_engine.security.egress import ExternalRequestError


@pytest.fixture
def account() -> WhatsAppAccount:
    return WhatsAppAccount(
        uuid4(), "https://whatsapp.com/channel/" + "A" * 24, "12345678901234@newsletter"
    )


@pytest.fixture
def proof(account: WhatsAppAccount) -> PublicationProof:
    attempt = uuid4()
    post_id = "ABCD-0123456789"
    return PublicationProof(
        attempt,
        uuid4(),
        uuid4(),
        account.destination_url,
        Language.EN,
        f"whatsapp:v1:{attempt}:{account.newsletter_id}:{post_id}",
        post_id,
        None,
        utc_now(),
        account.credential_ref,
    )


@pytest.fixture
def provider(account: WhatsAppAccount) -> metrics.WhatsAppMetrics:
    vault = AsyncMock(spec=CredentialVault)
    vault.resolve.return_value = SecretStr("fixture-token")
    return metrics.WhatsAppMetrics(async_sessionmaker(), [account], vault=vault)


@pytest.mark.parametrize(
    ("message", "total"),
    [
        ({"reactions": [{"emoji": "🔥", "count": 3}, {"emoji": "👍", "count": 4}]}, 7),
        ({"reactions": []}, 0),
        ({}, None),
        ({"reactions": [{"emoji": "🔥"}]}, None),
        ({"reactions": [{"emoji": "🔥", "count": True}]}, None),
    ],
)
async def test_only_reported_reactions_count(
    message,
    total,
    provider,
    proof,
    account,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    find = AsyncMock(return_value=message)
    monkeypatch.setattr(metrics, "find_newsletter_message", find)
    snapshot = await provider.read_metrics(proof)
    find.assert_awaited_once_with(
        SecretStr("fixture-token"), account.newsletter_id, proof.provider_post_id
    )
    assert snapshot.provider_reference == proof.provider_reference
    reading = snapshot.metrics[Metric.REACTIONS]
    assert reading.value == total
    assert reading.reason == (Unavailable.NOT_REPORTED if total is None else None)


async def test_only_confirmed_channel_and_account_are_read(
    provider,
    proof,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    find = AsyncMock(side_effect=ExternalRequestError("credential_unavailable"))
    monkeypatch.setattr(metrics, "find_newsletter_message", find)
    for invalid in (
        replace(proof, credential_ref=str(uuid4())),
        replace(proof, destination_url="https://whatsapp.com/channel/" + "B" * 24),
        replace(proof, provider_post_id="ABCD-0123456788"),
        replace(proof, attempt_id=uuid4()),
    ):
        with pytest.raises(MetricsUnavailable) as error:
            await provider.read_metrics(invalid)
        assert error.value.reason is Unavailable.UNVERIFIED_LINK
    find.assert_not_awaited()
    with pytest.raises(MetricsUnavailable) as error:
        await provider.read_metrics(proof)
    assert error.value.reason is Unavailable.ACCESS_DENIED
