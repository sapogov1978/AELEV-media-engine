import asyncio
from collections.abc import Callable
from html import escape
from importlib.resources import files
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, JsonValue, ValidationError

from aelev_media_engine.pagination import ReportTotal


async def _requested_total(
    response: Response,
    include_total: Annotated[
        bool, Query(description="Вернуть число записей после фильтрации в заголовке X-Total-Count.")
    ] = False,
) -> ReportTotal | None:
    if not include_total:
        return None

    def report(total: int) -> None:
        response.headers["X-Total-Count"] = str(total)

    return report


RequestedTotal = Annotated[ReportTotal | None, Depends(_requested_total)]
PAGE_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "headers": {
            "X-Total-Count": {
                "description": "Число записей до применения limit и offset при include_total=true.",
                "schema": {"type": "integer", "minimum": 0},
            }
        }
    }
}


_ASSETS = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.36.0"
_SCRIPT_HASH = "sha384-fUpRgC19yPykTqzdrUbdAg8NTiu16NEKf9U12J+IJWCg8/1mEI8f2+PEIz60Wyd+"
_STYLE_HASH = "sha384-z/AtSaOHGn5MJ5auAHXUypohywlIWLBZo1jeGmhdpVIbCnFhxAH92cwdV41oyINc"
_REQUEST_DEFINITIONS = "x-aelev-request-definitions"
_SWAGGER_INIT = files(__package__).joinpath("swagger.js").read_text(encoding="utf-8")


async def read_json_request[T: BaseModel](
    request: Request,
    schema: type[T],
    *,
    invalid_detail: str | Callable[[ValidationError], str],
    allow_empty: bool = False,
) -> T:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json" and not allow_empty:
        raise HTTPException(415, "Требуется application/json")
    buffer = bytearray()
    try:
        async with asyncio.timeout(10):
            async for chunk in request.stream():
                if chunk and content_type != "application/json":
                    raise HTTPException(415, "Требуется application/json")
                if len(buffer) + len(chunk) > 512 * 1024:
                    raise HTTPException(413, "Запрос слишком большой")
                buffer.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "Превышено время чтения запроса") from None
    try:
        return schema.model_validate_json(
            b"{}" if allow_empty and not buffer else buffer, strict=True
        )
    except ValidationError as exc:
        detail = invalid_detail(exc) if callable(invalid_detail) else invalid_detail
        raise HTTPException(422, detail) from None


def json_request_body(
    model: type[BaseModel], *, examples: dict[str, JsonValue] | None = None, required: bool = True
) -> dict[str, Any]:
    """Показать схему тела, которое обработчик сам читает с ограничением размера."""
    schema = model.model_json_schema(ref_template="#/components/schemas/Request_{model}")
    definitions = {
        f"Request_{name}": definition for name, definition in schema.pop("$defs", {}).items()
    }
    media_type: dict[str, Any] = {"schema": schema}
    if examples is not None:
        media_type["examples"] = examples
    return {
        "requestBody": {
            "required": required,
            "content": {"application/json": media_type},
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
        auth_url = escape(prefix + "/api/v1/auth", quote=True)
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
  <div id="swagger-ui" data-openapi="{openapi_url}" data-auth="{auth_url}"></div>
</body>
</html>""",
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": (
                    "default-src 'none'; connect-src 'self'; "
                    "script-src 'self' https://cdn.jsdelivr.net; "
                    "style-src 'self' https://cdn.jsdelivr.net 'unsafe-inline'; "
                    "img-src 'self' data:; form-action 'none'; base-uri 'none'; "
                    "frame-ancestors 'none'"
                ),
            },
        )

    @app.get("/docs/init.js", include_in_schema=False)
    async def swagger_init() -> Response:
        return Response(
            _SWAGGER_INIT,
            media_type="text/javascript",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )
