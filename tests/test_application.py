import json
from importlib.metadata import version

import pytest
from conftest import run_cli
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr, ValidationError

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.security.api import ActorCreateRequest, ActorUpdateRequest
from aelev_media_engine.security.models import Role


def test_database_url_normalizes_postgresql_driver() -> None:
    settings = Settings(database_url=SecretStr("postgres://editor@localhost/media"))
    assert settings.sqlalchemy_url().drivername == "postgresql+psycopg"


def test_validation_does_not_reveal_connection_string() -> None:
    invalid_url = "sqlite://secret-value@localhost/data"
    with pytest.raises(ValidationError) as captured:
        Settings(database_url=SecretStr(invalid_url))
    assert invalid_url not in str(captured.value)


async def test_openapi_groups_routes_by_responsibility() -> None:
    settings = Settings(database_url=SecretStr("postgresql://editor@localhost/media"))
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        response = await client.get("/openapi.json")

    assert response.status_code == 200
    schema = response.json()
    assert schema["info"]["version"] == version("aelev-media-engine")
    assert [tag["name"] for tag in schema["tags"]][:3] == [
        "default",
        "authorization",
        "webhooks",
    ]
    paths = schema["paths"]
    tags = {tag["name"]: tag["description"] for tag in schema["tags"]}
    assert tags["distribution"] == "Расписание, автоматические отправки, пауза и сверка."
    assert tags["languages"] == "Основной и рабочие языки редакции."
    language_path = "/api/v1/content/languages"
    assert set(paths[language_path]) == {"get", "put"}
    assert "409" in paths[language_path]["put"]["responses"]
    assert not any(
        path.startswith("/api/v1/distribution/")
        and (path.endswith("/manual") or "/manual/" in path)
        for path in paths
    )
    assert "/internal/tick" not in paths
    assert "/api/v1/content/{draft_id}/revisions" not in paths
    operation = paths["/api/v1/content"]["post"]
    assert all(item["name"] != "Idempotency-Key" for item in operation.get("parameters", []))
    post_body = operation["requestBody"]["content"]["application/json"]
    assert post_body["examples"]["post"]["value"]["title"] == "Методы исследования рынка"
    assert post_body["schema"]["properties"]["title"]["title"] == "Заголовок"
    tag_request = paths["/api/v1/content/{draft_id}/tags"]["put"]["requestBody"]
    tag_schema = tag_request["content"]["application/json"]["schema"]["properties"]["tags"]
    assert tag_schema["maxItems"] == 5
    assert paths["/healthz"]["get"]["tags"] == ["default"]
    assert paths["/readyz"]["get"]["tags"] == ["default"]
    assert paths["/webhooks/github"]["post"]["tags"] == ["webhooks"]
    assert paths["/webhooks/telegram"]["post"]["tags"] == ["webhooks"]
    assert paths["/webhooks/viber/{credential_id}"]["post"]["tags"] == ["webhooks"]
    for path, methods in paths.items():
        for operation in methods.values():
            tags = operation["tags"]
            assert ("default" in tags) == (path in {"/healthz", "/readyz"})
            assert ("authorization" in tags) == path.startswith("/api/v1/auth/")
            assert ("languages" in tags) == (path == language_path)


async def test_swagger_serves_login_form_script_and_describes_bearer_api() -> None:
    app = create_app(Settings(database_url=SecretStr("postgresql://editor@localhost/media")))
    transport = ASGITransport(app=app, root_path="/preview")
    async with AsyncClient(transport=transport, base_url="https://test") as client:
        page = await client.get("/docs")
        assert page.status_code == 200
        assert 'id="swagger-ui"' in page.text
        assert 'data-auth="/preview/api/v1/auth"' in page.text
        assert 'src="/preview/docs/init.js"' in page.text
        assert 'data-openapi="/preview/openapi.json"' in page.text
        assert "integrity=" in page.text
        csp = page.headers["Content-Security-Policy"]
        assert "connect-src 'self'" in csp and "form-action 'none'" in csp
        script = await client.get("/docs/init.js")
        assert script.status_code == 200
        assert script.headers["Content-Type"].startswith("text/javascript")
        assert script.headers["Cache-Control"] == "no-store"
        assert "persistAuthorization: false" in script.text
        schema = (await client.get("/openapi.json")).json()

    paths = schema["paths"]
    bearer = schema["components"]["securitySchemes"]["Bearer"]
    assert bearer["type"] == "http" and bearer["scheme"] == "bearer"
    assert "security" not in paths["/api/v1/auth/token"]["post"]
    assert "security" not in paths["/api/v1/auth/login"]["post"]
    assert "security" not in paths["/healthz"]["get"]
    assert "security" not in paths["/webhooks/telegram"]["post"]
    for route, operations in paths.items():
        if route.startswith("/api/v1/sources") or route in {
            "/api/v1/auth/session",
            "/api/v1/auth/logout",
            "/api/v1/auth/actors",
            "/api/v1/auth/actors/{actor_id}",
        }:
            assert all(
                operation["security"] == [{"Bearer": []}] for operation in operations.values()
            )
    login = paths["/api/v1/auth/login"]["post"]["requestBody"]["content"]["application/json"]
    assert login["schema"]["required"] == ["login", "password"]
    assert login["schema"]["properties"]["password"]["format"] == "password"
    expected_json = {
        "/api/v1/auth/token": "post",
        "/api/v1/auth/bootstrap": "post",
        "/api/v1/auth/actors": "post",
        "/api/v1/auth/actors/{actor_id}": "patch",
        "/api/v1/sources/internal": "post",
        "/api/v1/sources/external": "post",
        "/api/v1/sources/internal/{source_id}": "patch",
        "/api/v1/sources/external/{source_id}": "patch",
        "/api/v1/sources/external/{source_id}/enabled": "put",
    }
    for path, method in expected_json.items():
        assert paths[path][method]["requestBody"]["required"]
    models = schema["components"]["schemas"]
    assert set(models["SourceView"]["properties"]) == {"id", "url", "display_name", "enabled"}
    assert "x-aelev-request-definitions" not in json.dumps(schema)


async def test_live_process_can_report_unready_database() -> None:
    settings = Settings(
        database_url=SecretStr("postgresql://editor@127.0.0.1:1/media"),
        readiness_timeout_seconds=0.1,
    )
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.get("/healthz")).json() == {"status": "ok"}
        readiness = await client.get("/readyz")
        assert readiness.status_code == 503
        assert readiness.json() == {"status": "not_ready"}


async def test_source_sections_mount_crud_and_enable_switch() -> None:
    app = create_app(Settings(database_url=SecretStr("postgresql://editor@localhost/media")))
    paths = app.openapi()["paths"]
    prefix = "/api/v1/sources"
    expected = {}
    for section in ("internal", "external"):
        root = f"{prefix}/{section}"
        expected[root] = {"get", "post"}
        expected[root + "/{source_id}"] = {"get", "patch", "delete"}
        expected[root + "/{source_id}/diagnostics"] = {"get"}
        settings = "permissions" if section == "internal" else "polling"
        config_path = root + "/{source_id}/" + settings
        expected[config_path] = {"put"}
        payload = paths[config_path]["put"]["requestBody"]["content"]["application/json"]["schema"]
        fields = {"expected_version", "poll_interval_seconds"}
        if section == "internal":
            fields.update(("view", "store", "model"))
        assert set(payload["properties"]) == set(payload["required"]) == fields
        expected[root + "/{source_id}/removal"] = {"get"}
        removal = paths[root + "/{source_id}"]["delete"]
        assert "409" in removal["responses"]
        assert any(p["name"] == "confirmation" for p in removal["parameters"])
        toggle = root + "/{source_id}/enabled"
        expected[toggle] = {"put"}
        body = paths[root]["post"]["requestBody"]["content"]["application/json"]["schema"]
        assert set(body["properties"]) == {"url"}
        patch = paths[root + "/{source_id}"]["patch"]["requestBody"]["content"]["application/json"]
        assert not {"status", "enabled"}.intersection(patch["schema"]["properties"])
        assert set(patch["schema"]["properties"]) == {"url"}
        assert body["required"] == patch["schema"]["required"] == ["url"]
        for endpoint in (root, root + "/{source_id}", toggle):
            assert all(op["tags"] == [f"{section}-sources"] for op in paths[endpoint].values())

    preview = prefix + "/external/preview"
    expected[preview] = {"post"}
    assert paths[preview]["post"]["tags"] == ["external-sources"]
    schema = paths[preview]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert set(schema["properties"]) == {"url"}
    assert {path: set(methods) for path, methods in paths.items() if path.startswith(prefix)} == (
        expected
    )
    source_id = "b098db87-6479-4cad-af2e-3b2d33c7cb9e"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
        assert (await client.get(prefix)).status_code == 404
        assert (await client.post(prefix)).status_code == 404
        assert (await client.get(f"{prefix}/{source_id}")).status_code == 404
        for root in (prefix, f"{prefix}/internal", f"{prefix}/external"):
            for suffix in (
                "development",
                "timeline",
                f"{source_id}/history",
                f"{source_id}/revisions",
            ):
                assert (await client.get(f"{root}/{suffix}")).status_code == 404
            for action in ("confirm", "pause", "revoke", "archive", "import", "sync"):
                assert (await client.post(f"{root}/{source_id}/{action}")).status_code == 404
            assert (await client.post(f"{root}/manual-import")).status_code == 404
            assert (await client.post(f"{root}/github/discover")).status_code == 404


def test_openapi_documents_actor_roles_and_update_examples() -> None:
    schema = create_app(
        Settings(database_url=SecretStr("postgresql://editor@localhost/media"))
    ).openapi()
    create = schema["paths"]["/api/v1/auth/actors"]["post"]
    patch = schema["paths"]["/api/v1/auth/actors/{actor_id}"]["patch"]
    for role in Role:
        assert f"`{role.value}`" in create["description"]
        assert f"`{role.value}`" in patch["description"]
    assert "заменяет весь набор" in patch["description"]
    assert schema["components"]["schemas"]["Request_Role"]["enum"] == [role.value for role in Role]

    patch_json = patch["requestBody"]["content"]["application/json"]
    roles = patch_json["schema"]["properties"]["roles"]
    assert roles["$ref"] == "#/components/schemas/Request_Roles"
    assert "roles" not in patch_json["schema"].get("required", [])
    for example in patch_json["examples"].values():
        assert ActorUpdateRequest.model_validate_json(
            json.dumps(example["value"]), strict=True
        ).roles

    create_json = create["requestBody"]["content"]["application/json"]
    sample = create_json["examples"]["editor"]["value"]
    assert sample["password"] == ""
    draft = dict(sample, password="only-test-password")
    assert ActorCreateRequest.model_validate_json(json.dumps(draft), strict=True).roles == {
        Role.EDITOR
    }


@pytest.mark.postgres
async def test_ready_after_migration(postgres_schema: Settings) -> None:
    app = create_app(postgres_schema)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.get("/healthz")).status_code == 200
        assert (await client.get("/readyz")).status_code == 503
        run_cli(postgres_schema, "alembic", "upgrade", "head")
        readiness = await client.get("/readyz")
        assert readiness.status_code == 200
        assert readiness.json() == {"status": "ready"}


@pytest.mark.postgres
@pytest.mark.usefixtures("daily_backup_done")
def test_cli_probe_and_repeat_migration(migrated_schema: Settings) -> None:
    probe_command = ("aelev_media_engine", "enqueue-probe", "--key", "probe")
    original = json.loads(run_cli(migrated_schema, *probe_command))
    assert original["created"] is True

    run_cli(migrated_schema, "alembic", "upgrade", "head")
    run_cli(migrated_schema, "alembic", "check")
    assert json.loads(run_cli(migrated_schema, *probe_command)) == {
        "id": original["id"],
        "created": False,
    }

    run_cli(migrated_schema, "aelev_media_engine", "enqueue-probe", "--key", "next")
    worker = ("aelev_media_engine", "worker", "--once", "--max-jobs", "1", "--max-seconds", "2")
    result = json.loads(run_cli(migrated_schema, *worker))
    assert result["claimed"] == result["succeeded"] == 1
    assert result["timed_out"] is False
    assert json.loads(run_cli(migrated_schema, *worker))["succeeded"] == 1
    assert json.loads(run_cli(migrated_schema, *worker))["claimed"] == 0
