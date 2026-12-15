from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.jobs import utc_now
from aelev_media_engine.navigation import MENU, SETTINGS_TABS
from aelev_media_engine.security.access import Action, permits
from aelev_media_engine.security.api import require_api_session
from aelev_media_engine.security.models import ROLE_LABELS
from aelev_media_engine.security.sessions import CSRF_COOKIE, CSRF_HEADER
from aelev_media_engine.setup_components import GROUPS

_DIRECTORY = Path(__file__).parent
_ASSET_DIRECTORY = _DIRECTORY / "assets"
_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
_POST_HEADERS = {
    **_HEADERS,
    "Content-Security-Policy": _HEADERS["Content-Security-Policy"].replace(
        "img-src 'self'", "img-src 'self' blob:"
    ),
}
_WEB_MENU = (
    *MENU[:-1],
    (
        ("selection", "Журнал отбора", Action.MANAGE_SOURCES),
        ("system", "Состояние системы", Action.VIEW_OPERATIONAL_METRICS),
    ),
    MENU[-1],
)
_SECTION_PATHS = {name: f"/manage/{name}" for group in _WEB_MENU for name, _, _ in group}
_SECTION_PATHS.update({name: f"/manage/settings/{name}" for name in SETTINGS_TABS})
_SECTION_PATHS["adapter-requests"] = _SECTION_PATHS["platforms"]
_LOGIN_PATH = "/manage/login"
_SECTION_LOGIN_PATHS = {name: f"{_LOGIN_PATH}?section={name}" for name in _SECTION_PATHS}
_ROLES = {role.value: label for role, label in ROLE_LABELS.items()}
_ASSETS = {
    "manage.css": (_ASSET_DIRECTORY / "manage.css", "text/css"),
    "manage.js": (_ASSET_DIRECTORY / "manage.js", "text/javascript"),
    "pagination.js": (_ASSET_DIRECTORY / "pagination.js", "text/javascript"),
    "editorial.js": (_ASSET_DIRECTORY / "editorial.js", "text/javascript"),
    "deliveries.js": (_ASSET_DIRECTORY / "deliveries.js", "text/javascript"),
    "distribution.js": (_ASSET_DIRECTORY / "distribution.js", "text/javascript"),
    "users.js": (_ASSET_DIRECTORY / "users.js", "text/javascript"),
    "profile.js": (_ASSET_DIRECTORY / "profile.js", "text/javascript"),
    "password-setup.js": (_ASSET_DIRECTORY / "password-setup.js", "text/javascript"),
    "inspection.js": (_ASSET_DIRECTORY / "inspection.js", "text/javascript"),
    "sources.js": (_ASSET_DIRECTORY / "sources.js", "text/javascript"),
    "oauth-return.js": (_ASSET_DIRECTORY / "oauth-return.js", "text/javascript"),
    "platforms.js": (_ASSET_DIRECTORY / "platforms.js", "text/javascript"),
    "tags.js": (_ASSET_DIRECTORY / "tags.js", "text/javascript"),
    "reports.js": (_ASSET_DIRECTORY / "reports.js", "text/javascript"),
    "overview.js": (_ASSET_DIRECTORY / "overview.js", "text/javascript"),
    "languages.js": (_ASSET_DIRECTORY / "languages.js", "text/javascript"),
    "setup.js": (_ASSET_DIRECTORY / "setup.js", "text/javascript"),
    "setup_access.js": (_ASSET_DIRECTORY / "setup_access.js", "text/javascript"),
    "setup_links.js": (_ASSET_DIRECTORY / "setup_links.js", "text/javascript"),
    "telegram-form.js": (_ASSET_DIRECTORY / "telegram-form.js", "text/javascript"),
    "ui.js": (_ASSET_DIRECTORY / "ui.js", "text/javascript"),
}


def _login_url(section: str | None) -> str:
    return _SECTION_LOGIN_PATHS.get(section or "", _LOGIN_PATH)


def build_web_router(sessions: async_sessionmaker[AsyncSession]) -> APIRouter:
    router = APIRouter(prefix="/manage", include_in_schema=False)
    templates = Jinja2Templates(directory=str(_DIRECTORY / "templates"))

    @router.get("/assets/{name}")
    async def asset(name: str) -> FileResponse:
        file = _ASSETS.get(name)
        if file is None:
            raise HTTPException(404, "Файл не найден")
        path, media_type = file
        return FileResponse(
            path,
            media_type=media_type,
            headers={"X-Content-Type-Options": "nosniff"},
        )

    @router.get("/login")
    async def login(request: Request, section: str | None = None) -> Response:
        if section == "approvals":
            section = "posts"
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "title": "Вход",
                "page": "login",
                "login_destination": _SECTION_PATHS.get(section or "", "/manage"),
            },
            headers=_HEADERS,
        )

    @router.get("/settings/{tab}")
    async def settings_tab(request: Request, tab: str) -> Response:
        if tab == "adapter-requests":
            tab = "platforms"
        if tab not in SETTINGS_TABS:
            raise HTTPException(404, "Вкладка настроек не найдена")
        return await manage(request, tab)

    @router.get("")
    @router.get("/{section}")
    async def manage(request: Request, section: str | None = None) -> Response:
        if section == "approvals":
            query = request.url.query
            destination = f"/manage/posts?{query}" if query else "/manage/posts"
            return RedirectResponse(destination, status_code=303, headers=_HEADERS)
        if section == "adapter-requests":
            section = "platforms"
        if section is not None and section not in _SECTION_PATHS:
            raise HTTPException(404, "Раздел панели не найден")
        try:
            async with sessions() as session:
                _, principal = await require_api_session(
                    session, request, None, now=utc_now(), mutation=False
                )
        except HTTPException as error:
            if error.status_code != 401:
                raise
            return RedirectResponse(_login_url(section), status_code=303, headers=_HEADERS)

        permissions = [action for action in Action if permits(principal, action)]
        tabs = {
            key: label for key, (label, action) in SETTINGS_TABS.items() if action in permissions
        }
        menu = [
            {
                name: label
                for name, label, action in group
                if (action is None or action in permissions) and (name != "settings" or tabs)
            }
            for group in _WEB_MENU
        ]
        sections = {name: label for group in menu for name, label in group.items()}
        active_menu = "settings" if section in SETTINGS_TABS else section or "overview"
        tab = next(iter(tabs), None) if section == "settings" else section
        allowed = active_menu in sections and (active_menu != "settings" or tab in tabs)
        page = (
            ("settings" if tab == "installation" else tab)
            if active_menu == "settings"
            else active_menu
        )
        return templates.TemplateResponse(
            request,
            "manage.html",
            {
                "title": sections[active_menu] if allowed else "Доступ к управлению",
                "page": page if allowed else "forbidden",
                "menu": [group for group in menu if group],
                "active_menu": active_menu,
                "settings_tabs": tabs if active_menu == "settings" and allowed else {},
                "active_tab": tab,
                "section_paths": _SECTION_PATHS,
                "permissions": permissions,
                "login": principal.login,
                "roles": _ROLES,
                "component_groups": GROUPS,
                "login_url": _login_url(section),
                "csrf_cookie": CSRF_COOKIE,
                "csrf_header": CSRF_HEADER,
            },
            status_code=200 if allowed else 403,
            headers=_POST_HEADERS if allowed and page in {"posts", "cover"} else _HEADERS,
        )

    return router
