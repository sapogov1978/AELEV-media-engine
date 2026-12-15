import json
from collections.abc import Mapping
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import update
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_editorial_images import ImageStorageFixture, _png, _upload
from test_external_egress import Wire, response
from test_external_egress import wire as wire
from test_publication_targets import Sessions, _register
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login
from test_telegram_publication_runtime import vault_settings as vault_settings

from aelev_media_engine import jobs
from aelev_media_engine.adapters.threads import transport
from aelev_media_engine.adapters.threads.account import normalize_destination
from aelev_media_engine.adapters.threads.formatting import validate_control_text
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import automatic_worker, control_worker
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse
from aelev_media_engine.security.models import Credential

_ORIGIN = "https://editorial.test"
_PROFILE = "https://www.threads.com/@test.news"
_TOKEN = "test-only-long-lived-token"
_MEDIA = "https://images.example.com/approved.png?signature=fixture"


class SignedStorage(ImageStorageFixture):
    async def signed_read_url(self, key: str) -> str:
        assert key in self.objects
        return _MEDIA


class ThreadsAPI:
    def __init__(self, result: str) -> None:
        self.result = result
        self.containers: list[dict[str, str]] = []
        self.posts: list[dict[str, object]] = []
        self.writes: list[str] = []
        self.calls: list[str] = []
        self.token = _TOKEN

    async def __call__(
        self,
        path: str,
        *,
        token: SecretStr | None = None,
        params: Mapping[str, str] | None = None,
        form: Mapping[str, str] | None = None,
    ) -> ExternalResponse:
        form = dict(form or {})
        params = params or {}
        self.calls.append(path)
        if path == "/oauth/access_token":
            assert form["client_id"] == "12345"
            assert form["client_secret"] == "fixture-secret"
            assert form["code"] == "one-time-code"
            assert form["redirect_uri"] == _ORIGIN + "/api/v1/channels/threads/oauth/callback"
            return self.response({"access_token": "fixture-short-access-token"})
        if path == "/access_token":
            assert params["client_secret"] == "fixture-secret"
            assert params["access_token"] == "fixture-short-access-token"
            return self.response({"access_token": _TOKEN, "expires_in": 5_000_000})
        if path == "/refresh_access_token":
            assert params == {"grant_type": "th_refresh_token", "access_token": _TOKEN}
            self.token = "test-only-renewed-token"
            return self.response({"access_token": self.token, "expires_in": 5_000_000})

        assert token is not None and token.get_secret_value() == self.token
        if path == "/v1.0/me":
            return self.response({"id": "1001", "username": "Test.News"})
        if path == "/v1.0/1001/threads_publishing_limit":
            return self.response({"data": [{"quota_usage": 1}]})
        if path.endswith("/insights"):
            return self.response(
                {"data": [{"name": "followers_count", "total_value": {"value": 0}}]}
            )
        if path == "/v1.0/1001/threads":
            assert form["media_type"] in ("TEXT", "IMAGE")
            if form["media_type"] == "IMAGE":
                assert form["image_url"] == _MEDIA
            self.containers.append(form)
            return self.response({"id": str(2000 + len(self.containers))})
        if path == "/v1.0/1001/threads_publish":
            self.writes.append(form["creation_id"])
            container = self.containers[int(form["creation_id"]) - 2001]
            if self.result == "denied" and len(self.writes) == 2:
                return self.response({"error": {"code": 190}}, 400)
            identifier = str(3001 + len(self.posts))
            self.posts.append(
                {
                    "id": identifier,
                    "owner": {"id": "1001"},
                    "username": "test.news",
                    "text": container["text"],
                    "media_type": ("IMAGE" if container["media_type"] == "IMAGE" else "TEXT_POST"),
                    "timestamp": utc_now().isoformat(),
                }
            )
            if self.result == "lost-response" and len(self.posts) == 2:
                raise ExternalRequestError("timeout")
            return self.response({"id": identifier})
        identifier = path.rsplit("/", 1)[-1]
        if params == {"fields": "status"}:
            state = "PUBLISHED" if identifier in self.writes else "FINISHED"
            return self.response({"id": identifier, "status": state})
        return self.response(next(post for post in self.posts if post["id"] == identifier))

    @staticmethod
    def response(data: dict[str, object], status: int = 200) -> ExternalResponse:
        return ExternalResponse(
            status, "application/json", {}, json.dumps(data).encode(), transport.ORIGIN
        )


def test_threads_profile_and_text_limit() -> None:
    assert normalize_destination("https://threads.net/@Test.News/?xmt=example") == _PROFILE
    for invalid in (
        "https://www.threads.com.evil.test/@test.news",
        "https://www.threads.com/@test.news/post/abc",
        "https://user@www.threads.com/@test.news",
    ):
        assert normalize_destination(invalid) is None
    assert validate_control_text(None, "📈" * 125)
    with pytest.raises(ValueError, match="500"):
        validate_control_text(None, "📈" * 125 + "!")


async def test_threads_transport_uses_fixed_origin_and_does_not_follow_redirect(wire: Wire) -> None:
    wire.responses.append(response(302, b"", b"Location: https://elsewhere.example/token"))
    with pytest.raises(ExternalRequestError, match="too_many_redirects"):
        await transport.request(
            "/v1.0/1001/threads", token=SecretStr(_TOKEN), form={"text": "Привет"}
        )
    [stream] = wire.streams
    assert stream.tls_hostname == "graph.threads.com"
    assert b"POST /v1.0/1001/threads " in stream.request
    assert b"authorization: Bearer " + _TOKEN.encode() in stream.request
    assert parse_qs(stream.request.partition(b"\r\n\r\n")[2].decode()) == {"text": ["Привет"]}
    assert wire.resolutions == [("graph.threads.com", 443)]


@pytest.mark.postgres
@pytest.mark.parametrize(
    "scenario", ["missing-photo", "photo", "lost-response", "denied", "refresh"]
)
async def test_threads_oauth_control_and_automatic_release(
    migrated_schema: Settings,
    database_sessions: Sessions,
    vault_settings: None,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    api = ThreadsAPI(scenario)
    monkeypatch.setattr(transport, "request", api)
    monkeypatch.setattr(control_worker, "_RECONCILE_DELAY", timedelta(0))
    monkeypatch.setattr(automatic_worker, "_RECONCILE_DELAY", timedelta(0))
    monkeypatch.setattr(jobs, "retry_delay", lambda _: timedelta(0))
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        image_storage=SignedStorage(),
        inbound_settings=InboundSettings(tick_secret=SecretStr(_TICK_SECRET), tick_max_jobs=1),
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url=_ORIGIN) as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        headers = {"Origin": _ORIGIN, **csrf(client)}
        platform = await _register(
            client,
            {
                "name": "Threads Test",
                "destinations": [
                    {"language": "ru", "url": "https://threads.net/@Test.News"},
                    {"language": "en", "enabled": False},
                    {"language": "sr-Latn", "enabled": False},
                ],
            },
        )
        assert platform["adapter"] == "threads"
        start = await client.post(
            "/api/v1/channels/threads/oauth/start",
            headers=headers,
            json={
                "platform_id": platform["id"],
                "expected_version": platform["version"],
                "client_id": "12345",
                "client_secret": "fixture-secret",
            },
        )
        assert start.status_code == 200, start.text
        auth = urlsplit(start.json()["authorization_url"])
        query = parse_qs(auth.query)
        assert auth.hostname == "threads.com" and query["client_id"] == ["12345"]
        assert "fixture-secret" not in start.text
        payload = {"state": query["state"][0], "code": "one-time-code"}
        callback = await client.get("/api/v1/channels/threads/oauth/callback", params=payload)
        assert callback.headers["Cache-Control"] == "no-store"
        assert 'data-csrf-header="X-AELEV-CSRF"' in callback.text
        assert "one-time-code" not in callback.text
        finish = "/api/v1/channels/threads/oauth/finish"
        linked = await client.post(finish, headers=headers, json=payload)
        assert linked.status_code == 204, linked.text
        assert (await client.post(finish, headers=headers, json=payload)).status_code == 409
        [current] = (await client.get("/api/v1/channels")).json()
        assert _TOKEN not in json.dumps(current)
        destination = next(item for item in current["destinations"] if item["language"] == "ru")
        assert destination["url"] == _PROFILE and destination["credentials_configured"]
        if scenario == "refresh":
            async with database_sessions.begin() as session:
                await session.execute(
                    update(Credential)
                    .where(Credential.provider == "threads", Credential.operation == "publish")
                    .values(updated_at=utc_now() - timedelta(days=8))
                )
        route_path = f"/api/v1/channels/control-routes/{destination['control_route_id']}"
        route = (await client.get(route_path)).json()
        controlled = await client.post(
            route_path + "/approvals",
            headers=headers,
            json={
                "expected_route_token": route["route_token"],
                "scheduled_at": None,
                "text": "Маршрут Threads",
            },
        )
        assert controlled.status_code == 200, controlled.text
        for _ in range(3):
            await _tick(client)
        assert (await client.get(route_path)).json()["qualified_at"], (api.calls, api.writes)
        assert len(api.posts) == 1

        draft = await client.post(
            "/api/v1/content",
            headers=headers,
            json={
                "language": "ru",
                "title": "Результат",
                "text": "Сборка работает.",
                "author_approved": True,
            },
        )
        assert draft.status_code == 201, draft.text
        identifier = draft.json()["id"]
        base = f"/api/v1/content/{identifier}"
        version = draft.json()["version"]
        if scenario != "missing-photo":
            uploaded = await _upload(client, base, headers, _png("blue", size=(320, 320)), version)
            assert uploaded.status_code == 200, uploaded.text
            version = uploaded.json()["version"]
        languages = await client.put(
            base + "/release-languages",
            headers=headers,
            json={
                "version": version,
                "languages": ["ru"],
            },
        )
        assert languages.status_code == 200, languages.text
        review = (await client.get(base + "/review")).json()
        accepted = await client.post(
            base + "/review",
            headers=headers,
            json={
                "expected_version": review["version"],
                "expected_review_token": review["review_token"],
                "decision": "accepted",
            },
        )
        assert accepted.status_code == 200, accepted.text
        endpoint = f"/api/v1/approvals/{identifier}"
        preview = await client.put(
            endpoint + "/destinations",
            headers=headers,
            json={
                "expected_version": 0,
                "platform_names": [current["name"]],
                "automatic_routes": {destination["id"]: destination["control_route_id"]},
            },
        )
        assert preview.status_code == 200, preview.text
        released = await client.post(
            endpoint,
            headers=headers,
            json={
                "expected_preview_token": preview.json()["preview_token"],
                "publish_now": True,
            },
        )
        if scenario == "missing-photo":
            assert released.status_code == 409 and "фото" in released.text
            assert len(api.writes) == 1
            return
        assert released.status_code == 200, released.text
        for _ in range(4):
            await _tick(client)
        [delivery] = (await client.get(f"/api/v1/distribution/{identifier}/automatic")).json()
        assert delivery["attempt_state"] == ("absent" if scenario == "denied" else "published"), (
            delivery,
            api.calls,
            api.writes,
        )
        assert delivery["send_number"] == 1
        assert api.writes == ["2001", "2002"]
        assert api.calls.count("/refresh_access_token") == int(scenario == "refresh")
        if scenario != "denied":
            assert api.posts[-1]["text"] == "Результат\n\nСборка работает."
            assert api.posts[-1]["media_type"] == "IMAGE"


@pytest.mark.postgres
async def test_threads_profile_connects_in_the_web_panel(
    migrated_schema: Settings, vault_settings: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    playwright = pytest.importorskip("playwright.async_api")
    from test_web_own_release import _editor_page

    api = ThreadsAPI("text")
    monkeypatch.setattr(transport, "request", api)
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)})
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url=_ORIGIN) as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        platform = await _register(
            client,
            {
                "name": "Threads Test",
                "destinations": [
                    {"language": "ru", "url": _PROFILE},
                    {"language": "en", "enabled": False},
                    {"language": "sr-Latn", "enabled": False},
                ],
            },
        )
        async with _editor_page(client) as page:
            settings = _ORIGIN + f"/manage/settings/platforms?platform={platform['id']}"
            await page.goto(settings)
            await page.get_by_text("Подключить аккаунт", exact=True).click()
            await page.get_by_label("Threads App ID", exact=True).fill("12345")
            await page.get_by_label("Threads App Secret", exact=True).fill("fixture-secret")
            # The existing browser fixture blocks real requests to Meta.
            async with page.expect_event(
                "requestfailed",
                predicate=lambda request: urlsplit(request.url).netloc == "threads.com",
            ) as redirected:
                await page.get_by_role("button", name="Подключить через Threads").click()
            provider_request = await redirected.value
            auth = urlsplit(provider_request.url)
            query = parse_qs(auth.query)
            assert auth.path == "/oauth/authorize" and query["client_id"] == ["12345"]
            assert query["redirect_uri"] == [_ORIGIN + "/api/v1/channels/threads/oauth/callback"]
            page = await page.context.new_page()
            await page.goto(
                query["redirect_uri"][0] + "?code=one-time-code&state=" + query["state"][0]
            )
            await playwright.expect(page.get_by_role("status")).to_contain_text("Доступ подключён.")
            assert urlsplit(page.url).query == ""
            await page.goto(settings)
            await playwright.expect(page.get_by_text("Доступ настроен", exact=True)).to_be_visible()
            assert not api.writes
