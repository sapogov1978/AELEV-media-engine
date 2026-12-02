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
const auth = new URL("auth/", api)
const csrfCookie = root.dataset.csrfCookie + "="
const writeMethods = new Set(["POST", "PUT", "PATCH", "DELETE"])
const loginForm = document.getElementById("swagger-login")
const loginButton = loginForm.querySelector("button")
const logoutButton = document.getElementById("swagger-logout")
const sessionStatus = document.getElementById("swagger-session-status")
let sessionUpdate = 0

function addCsrf(headers) {
  const cookie = document.cookie.split("; ").find(value => value.startsWith(csrfCookie))
  if (cookie) headers[root.dataset.csrfHeader] = cookie.slice(csrfCookie.length)
}

function showSession(actor) {
  sessionUpdate += 1
  loginForm.hidden = Boolean(actor)
  logoutButton.hidden = !actor
  sessionStatus.textContent = actor
    ? "Вы вошли как " + actor.login + "."
    : "Войдите, чтобы выполнять защищённые операции."
}

async function authRequest(action, options) {
  const response = await fetch(new URL(action, auth), {cache: "no-store", ...options})
  const data = response.status === 204 ? null : await response.json().catch(() => null)
  if (!response.ok) {
    const error = new Error(typeof data?.detail === "string" ? data.detail : "Сервис недоступен.")
    error.status = response.status
    throw error
  }
  return data
}

async function refreshSession() {
  const update = ++sessionUpdate
  try {
    const result = await authRequest("session")
    if (update === sessionUpdate) showSession(result.actor)
  } catch (error) {
    if (update !== sessionUpdate) return
    if (error.status === 401) showSession(null)
    else {
      loginForm.hidden = false
      sessionStatus.textContent = "Не удалось проверить сессию."
    }
  }
}

loginForm.addEventListener("submit", async event => {
  event.preventDefault()
  loginButton.disabled = true
  try {
    const result = await authRequest("login", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(Object.fromEntries(new FormData(loginForm)))
    })
    loginForm.reset()
    showSession(result.actor)
  } catch (error) {
    sessionStatus.textContent = error.message
  } finally {
    loginButton.disabled = false
  }
})

logoutButton.addEventListener("click", async () => {
  logoutButton.disabled = true
  try {
    const headers = {}
    addCsrf(headers)
    await authRequest("logout", {method: "POST", headers})
    showSession(null)
  } catch (error) {
    if (error.status === 401) showSession(null)
    else sessionStatus.textContent = error.message
  } finally {
    logoutButton.disabled = false
  }
})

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
      addCsrf(request.headers)
    }
    return request
  },
  responseInterceptor(response) {
    const target = new URL(response.url, location.href)
    if (target.origin === location.origin && target.pathname.startsWith(api.pathname)
        && (response.status === 401 || target.href === new URL("login", auth).href
            || target.href === new URL("logout", auth).href)) {
      void refreshSession()
    }
    return response
  }
})
void refreshSession()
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
  <style>
    #swagger-session {{ padding-top: 1rem }}
    #swagger-login:not([hidden]) {{
      display: flex; flex-wrap: wrap; gap: .75rem; align-items: end;
    }}
    #swagger-login label {{ display: grid; gap: .25rem }}
    #swagger-login input {{ margin: 0 }}
  </style>
</head>
<body>
  <aside id="swagger-session" class="swagger-ui wrapper" aria-label="Вход в Media Engine">
    <p id="swagger-session-status" role="status">Проверка сессии…</p>
    <form id="swagger-login" method="post" hidden>
      <label>Логин <input name="login" type="text" autocomplete="username" required></label>
      <label>Пароль <input name="password" type="password" autocomplete="current-password"
                           required></label>
      <button type="submit" class="btn">Войти</button>
    </form>
    <button id="swagger-logout" type="button" class="btn" hidden>Выйти</button>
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
