import asyncio
import json
from base64 import b64encode
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import select
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_editorial_images import _upload
from test_external_egress import Wire, response
from test_external_egress import wire as wire
from test_publication_targets import (
    Sessions,
    _approve_texts,
    _choose,
    _confirm,
    _new_draft,
    _register,
)
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login
from test_viber_channel_setup import _ACCOUNT, _MISSING, _OK, _SENT, _TOKEN

from aelev_media_engine.adapters.viber.control import preview_format
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.image_api import DraftImageView
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.security.models import SecurityAudit

_CHANNEL = "https://invite.viber.com/?g2=TestInvite%2F%2B0123"
_MEDIA = "https://storage.example.org/file.jpeg?signature=fixture"


class _Storage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def put(self, key: str, content: bytes, media_type: str) -> None:
        assert media_type == "image/jpeg"
        self.objects[key] = content

    async def get(self, key: str, size: int) -> bytes:
        return self.objects[key]

    async def signed_read_url(self, key: str) -> str:
        assert key.endswith(".jpeg")
        assert self.objects[key] == self.objects[key.removesuffix(".jpeg")]
        return _MEDIA


def test_viber_format_counts_the_whole_message() -> None:
    request = AutomaticDeliveryRequest(
        uuid4(),
        uuid4(),
        uuid4(),
        _CHANNEL,
        Language("ru"),
        "account",
        "Тема",
        "Заметка",
        source_url="https://example.org/story",
        source_attribution="link",
        editorial_tag="#Development",
        tags=("#один", "#два"),
    )
    message = preview_format(request)
    assert (
        message.text
        == "*Тема*\n\nЗаметка\n\nhttps://example.org/story\n\n#Development\n\n#один #два"
    )
    assert (message.used, message.maximum) == (len(message.text), 7000)
    image = DraftImageView(
        id=uuid4(), media_type="image/jpeg", size=1_000_000, sha256="a" * 64, url="/image"
    )
    caption = preview_format(replace(request, image=image))
    assert caption.text == message.text and caption.maximum == 768
    for change in ({"media_type": "image/png"}, {"size": 1_000_001}):
        with pytest.raises(ValueError, match="JPEG"):
            preview_format(replace(request, image=image.model_copy(update=change)))
    with pytest.raises(ValueError):
        preview_format(replace(request, source_attribution="forward"))


@pytest.mark.postgres
@pytest.mark.parametrize(
    "photo,expected_state",
    [(False, "accepted"), (True, "accepted"), (False, "unknown"), (False, "absent")],
)
async def test_automatic_viber_channel_from_approval_to_editor_confirmation(
    migrated_schema: Settings,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    wire: Wire,
    photo: bool,
    expected_state: str,
) -> None:
    monkeypatch.setenv(
        "AELEV_MEDIA_CREDENTIAL_KEYS_JSON", json.dumps({"test": b64encode(bytes(32)).decode()})
    )
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY", "test")
    monkeypatch.setenv("AELEV_MEDIA_PUBLIC_URL", "https://editorial.test")
    answers: dict[str, list[object]] = {
        "accepted": [_MISSING, _OK, {**_SENT, "message_token": 4321}],
        "unknown": [{}],
        "absent": [{"status": 12}],
    }
    wire.responses.extend(
        response(200, json.dumps(item).encode(), b"Content-Type: application/json")
        for item in [_ACCOUNT, _ACCOUNT, _SENT, _ACCOUNT, *answers[expected_state]]
    )
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        image_storage=_Storage(),
        inbound_settings=InboundSettings(tick_secret=SecretStr(_TICK_SECRET)),
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        platform = await _register(
            client,
            {
                "name": "Канал редакции",
                "adapter": "viber",
                "credential_mode": "separate",
                "destinations": [
                    {
                        "language": "ru",
                        "url": _CHANNEL,
                        "credentials": {"token": _TOKEN, "channel_name": _ACCOUNT["name"]},
                    },
                    {"language": "en", "enabled": False},
                    {"language": "sr-Latn", "enabled": False},
                ],
            },
        )
        [target] = [item for item in platform["destinations"] if item["enabled"]]
        route = "/api/v1/channels/control-routes/" + target["control_route_id"]
        token = (await client.get(route)).json()["route_token"]
        control = await client.post(
            route + "/approvals",
            headers=csrf(client),
            json={"text": "Проверка", "expected_route_token": token},
        )
        assert control.status_code == 200, control.text
        confirmed = await client.post(
            route + "/approvals/" + control.json()["id"] + "/confirm", headers=csrf(client)
        )
        assert confirmed.status_code == 200, confirmed.text

        draft = await _new_draft(client, "Обычная публикация.")
        if photo:
            with BytesIO() as output, Image.new("RGB", (3, 3), "blue") as image:
                image.save(output, format="JPEG")
                upload = await _upload(
                    client,
                    f"/api/v1/content/{draft}",
                    csrf(client),
                    output.getvalue(),
                    1,
                    media_type="image/jpeg",
                )
            assert upload.status_code == 200, upload.text
        await _approve_texts(client, database_sessions, draft)
        preview = await _choose(client, draft, 0, [platform["name"]])
        approval = await _confirm(client, draft, preview["preview_token"])
        path = f"/api/v1/distribution/{draft}"
        scheduled = await client.put(
            path + "/schedule",
            headers=csrf(client),
            json={
                "approval_id": approval["id"],
                "scheduled_at": (utc_now() - timedelta(seconds=1)).isoformat(),
            },
        )
        assert scheduled.status_code == 200, scheduled.text
        assert len(scheduled.json()["automatic_targets"]) == 1
        await _tick(client)
        entries = await client.get(path + "/automatic")
        [entry] = entries.json()
        assert entry["attempt_state"] == expected_state, entries.text
        confirm = path + "/automatic/" + entry["intent_id"] + "/confirm"
        proof = {"attempt_id": entry["attempt_id"], "send_number": entry["send_number"]}
        if expected_state == "absent":
            assert entry["rejection"] == "rate_limited" and entry["job_state"] == "queued"
            assert not entry["can_confirm"]
            refused = await client.post(confirm, headers=csrf(client), json=proof)
            assert refused.status_code == 409
            await _tick(client)
            assert len(wire.streams) == 5
            return
        assert entry["job_state"] == "succeeded"
        assert entry["can_confirm"] and not entry["can_reconcile"] and not entry["can_verify_link"]
        assert _TOKEN not in entries.text and _MEDIA not in entries.text
        plan = await client.get(
            "/api/v1/content/media-plan", params={"platform_id": platform["id"]}
        )
        [account] = [
            d
            for day in plan.json()["days"]
            for post in day["entries"]
            if post["draft_id"] == draft
            for d in post["destinations"]
        ]
        assert account["confirmation"] == {"intent_id": entry["intent_id"], "send_number": 1}
        assert account["attempt_id"] == entry["attempt_id"]
        assert (await client.post(confirm, json=proof)).status_code == 403
        for stale in ({"send_number": 2}, {"attempt_id": str(uuid4())}):
            assert (
                await client.post(confirm, headers=csrf(client), json={**proof, **stale})
            ).status_code == 409
        if photo:
            from test_web_own_release import _editor_page

            async with _editor_page(client) as page:
                await page.goto(f"{client.base_url}/manage/distribution")
                await page.get_by_label("Площадка публикации").select_option(platform["id"])
                visible = page.get_by_role("button", name="Подтвердить публикацию · Русский")
                page.once("dialog", lambda dialog: dialog.accept())
                await visible.click(timeout=5000)
                await page.get_by_text("Канал редакции · Русский · Опубликовано").wait_for(
                    timeout=5000
                )
                assert await visible.count() == 0
        first, second = await asyncio.gather(
            *(client.post(confirm, headers=csrf(client), json=proof) for _ in range(2))
        )
        assert first.status_code == second.status_code == 200, (first.text, second.text)
        assert first.json() == second.json() and first.json()["attempt_state"] == "published"
        if expected_state == "accepted":
            assert first.json()["provider_reference"] == entry["provider_reference"]
        await _tick(client)
        [done] = (await client.get(path + "/automatic")).json()
        assert not done["can_confirm"] and done["attempt_state"] == "published"
        async with database_sessions() as session:
            actor = (
                await session.scalars(
                    select(SecurityAudit.actor_id).where(
                        SecurityAudit.subject_id == UUID(entry["attempt_id"]),
                        SecurityAudit.action == "publication.automatic_confirmed_by_editor",
                    )
                )
            ).one()
            assert actor is not None
        posts = [
            json.loads(bytes(stream.request).split(b"\r\n\r\n", 1)[1])
            for stream in wire.streams
            if bytes(stream.request).startswith(b"POST /pa/post ")
        ]
        fields = {
            "from": "sender-fixture",
            "auth_token": _TOKEN,
            "type": "text",
            "text": "*Заголовок*\n\nОбычная публикация.",
        }
        if photo:
            fields.update(type="picture", media=_MEDIA)
        assert posts[1:] == [fields] * (2 if expected_state == "accepted" else 1)
