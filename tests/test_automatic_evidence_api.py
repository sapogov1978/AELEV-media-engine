from datetime import datetime
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from test_automatic_delivery_app import AutomaticPublisherFixture
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.publication import automatic_operator
from aelev_media_engine.publication.automatic_models import AutomaticDeliveryIntent
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.automatic_worker import AutomaticDeliveryStatus
from aelev_media_engine.publication.control_transport import ControlObservation


class EvidencePublisher(AutomaticPublisherFixture):
    async def verify_publication_url(
        self, request: AutomaticDeliveryRequest, publication_url: str, *, reserved_at: datetime
    ) -> ControlObservation:
        raise AssertionError("Проверка ссылки выполняется воркером")


@pytest.mark.postgres
async def test_reconcile_accepts_optional_publication_url_after_authorization(
    migrated_schema: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft_id, intent_id = uuid4(), uuid4()
    destination_url = "https://social.example/@aelev"
    publication_url = f"{destination_url}/12345"
    intent = AutomaticDeliveryIntent(
        id=intent_id,
        draft_id=draft_id,
        approval_id=uuid4(),
        destination_id=uuid4(),
        route_id=uuid4(),
        destination_url=destination_url,
    )
    load = AsyncMock(return_value=intent)
    enqueue = AsyncMock()
    status = AutomaticDeliveryStatus(
        intent_id=intent_id,
        job_state=None,
        attempt_id=uuid4(),
        attempt_state="unknown",
        provider_reference=None,
        send_number=1,
        cancelled_at=None,
    )
    monkeypatch.setattr(automatic_operator, "load_automatic_intent", load)
    monkeypatch.setattr(automatic_operator, "enqueue_automatic_reconciliation", enqueue)
    monkeypatch.setattr(
        automatic_operator, "get_automatic_delivery_status", AsyncMock(return_value=status)
    )
    connected_adapters = {
        "evidence": EvidencePublisher(),
        "lookup": AutomaticPublisherFixture(),
    }
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        control_adapters={},
        automatic_adapters=connected_adapters,
    )
    path = f"/api/v1/distribution/{draft_id}/automatic/{intent_id}/reconcile"
    schema_path = "/api/v1/distribution/{draft_id}/automatic/{intent_id}/reconcile"
    body = app.openapi()["paths"][schema_path]["post"]["requestBody"]
    assert body["required"] is False
    assert "publication_url" in body["content"]["application/json"]["schema"]["properties"]

    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editor.test") as client,
    ):
        anonymous = await client.post(path, json={"publication_url": 42})
        assert anonymous.status_code == 401
        actor_id = UUID(await create_owner(client))
        await login(client, "owner", _OWNER_PASSWORD)

        forbidden = await client.post(path, json={"publication_url": 42})
        assert forbidden.status_code == 403
        malformed = await client.post(
            path, headers=csrf(client), json={"publication_url": "not-url"}
        )
        assert malformed.status_code == 422
        insecure = await client.post(
            path, headers=csrf(client), json={"publication_url": "http://social.example/12345"}
        )
        assert insecure.status_code == 422
        text = await client.post(path, headers=csrf(client), content=publication_url)
        assert text.status_code == 415
        load.assert_not_awaited()
        enqueue.assert_not_awaited()

        for payload in (None, {}, {"publication_url": publication_url}):
            response = (
                await client.post(path, headers=csrf(client))
                if payload is None
                else await client.post(path, headers=csrf(client), json=payload)
            )
            assert response.status_code == 202, response.text
            assert response.json()["attempt_state"] == "unknown"
            load_args = load.await_args
            enqueue_args = enqueue.await_args
            assert load_args is not None and enqueue_args is not None
            assert load_args.args[2:] == (draft_id, intent_id)
            assert enqueue_args.args[1:] == (intent_id,)
            assert enqueue_args.kwargs == {
                "adapter_keys": frozenset(connected_adapters),
                "publication_url": (payload or {}).get("publication_url"),
                "actor_id": actor_id,
                "evidence_adapter_keys": frozenset({"evidence"}),
            }
