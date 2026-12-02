from html import escape
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel

from aelev_media_engine.security.sessions import CSRF_COOKIE, CSRF_HEADER

_ASSETS = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.36.0"
_SCRIPT_HASH = "sha384-fUpRgC19yPykTqzdrUbdAg8NTiu16NEKf9U12J+IJWCg8/1mEI8f2+PEIz60Wyd+"
_STYLE_HASH = "sha384-z/AtSaOHGn5MJ5auAHXUypohywlIWLBZo1jeGmhdpVIbCnFhxAH92cwdV41oyINc"
_REQUEST_DEFINITIONS = "x-aelev-request-definitions"
_SWAGGER_INIT = """
const root = document.getElementById("swagger-ui")
const schema = new URL(root.dataset.openapi, location.href)
const api = new URL("api/v1/", schema)
const csrfCookie = root.dataset.csrfCookie + "="
const writeMethods = new Set(["POST", "PUT", "PATCH", "DELETE"])

window.ui = SwaggerUIBundle({
  url: schema.href,
  dom_id: "#swagger-ui",
  presets: [SwaggerUIBundle.presets.apis, SwaggerUIBundle.SwaggerUIStandalonePreset],
  deepLinking: true,
  validatorUrl: null,
  showMutatedRequest: false,
  requestInterceptor(request) {
    const target = new URL(request.url, location.href)
    if (target.origin === location.origin && target.pathname.startsWith(api.pathname)
        && writeMethods.has(request.method?.toUpperCase())) {
      const cookie = document.cookie.split("; ").find(value => value.startsWith(csrfCookie))
      if (cookie) request.headers[root.dataset.csrfHeader] = cookie.slice(csrfCookie.length)
    }
    return request
  }
})
"""


def json_request_body(model: type[BaseModel]) -> dict[str, Any]:
    """Показать схему тела, которое обработчик сам читает с ограничением размера."""
    schema = model.model_json_schema(ref_template="#/components/schemas/Request_{model}")
    definitions = {
        f"Request_{name}": definition for name, definition in schema.pop("$defs", {}).items()
    }
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": schema}},
        },
        _REQUEST_DEFINITIONS: definitions,
    }


def install_api_docs(app: FastAPI) -> None:
    default_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        schema = default_openapi()
        components = schema.setdefault("components", {}).setdefault("schemas", {})
        for path in schema["paths"].values():
            for operation in path.values():
                components.update(operation.pop(_REQUEST_DEFINITIONS, {}))
        return schema

    app.openapi = openapi  # type: ignore[method-assign]

    @app.get("/docs", include_in_schema=False)
    async def swagger(request: Request) -> HTMLResponse:
        prefix = str(request.scope.get("root_path", "")).rstrip("/")
        openapi_url = escape(prefix + (app.openapi_url or "/openapi.json"), quote=True)
        init_url = escape(prefix + "/docs/init.js", quote=True)
        return HTMLResponse(
            f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>AELEV Media Engine · Swagger UI</title>
  <link rel="stylesheet" href="{_ASSETS}/swagger-ui.css"
        integrity="{_STYLE_HASH}" crossorigin="anonymous">
  <script defer src="{_ASSETS}/swagger-ui-bundle.js"
          integrity="{_SCRIPT_HASH}" crossorigin="anonymous"></script>
  <script defer src="{init_url}"></script>
</head>
<body>
  <aside class="swagger-ui wrapper">
    <p>Для защищённых операций сначала выполните
       <a href="#/authorization/login_api_v1_auth_login_post">POST /api/v1/auth/login</a>.
       После входа Swagger использует сессию браузера.</p>
  </aside>
  <div id="swagger-ui" data-openapi="{openapi_url}"
       data-csrf-cookie="{CSRF_COOKIE}" data-csrf-header="{CSRF_HEADER}"></div>
</body>
</html>""",
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": (
                    "default-src 'none'; connect-src 'self'; "
                    "script-src 'self' https://cdn.jsdelivr.net; "
                    "style-src 'self' https://cdn.jsdelivr.net 'unsafe-inline'; "
                    "img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'"
                ),
            },
        )

    @app.get("/docs/init.js", include_in_schema=False)
    async def swagger_init() -> Response:
        return Response(_SWAGGER_INIT, media_type="text/javascript")
