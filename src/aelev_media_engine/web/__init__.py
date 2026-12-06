from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Action, AuthorizationError, authorize
from aelev_media_engine.security.api import require_api_session
from aelev_media_engine.security.models import Role
from aelev_media_engine.security.sessions import CSRF_COOKIE, CSRF_HEADER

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
_SECTIONS = {
    "users": ("Пользователи", Action.MANAGE_ACTORS),
    "internal-sources": ("Внутренние источники", Action.MANAGE_SOURCES),
    "external-sources": ("Внешние источники", Action.MANAGE_SOURCES),
    "posts": ("Посты", Action.MANAGE_PUBLICATIONS),
    "distribution": ("Выпуск и расписание", Action.MANAGE_PUBLICATIONS),
    "platforms": ("Площадки", Action.MANAGE_DESTINATIONS),
    "adapter-requests": ("Заявки на адаптеры", Action.MANAGE_DESTINATIONS),
    "tags": ("Теги", Action.MANAGE_PUBLICATIONS),
    "reports": ("Отчёты", Action.VIEW_REPORTS),
    "profile": ("Личный кабинет", None),
}
_ROLES = {
    Role.AUTHOR.value: "Автор",
    Role.EDITOR.value: "Редактор",
    Role.ADMINISTRATOR.value: "Администратор",
}
_ASSETS = {
    "manage.css": (_ASSET_DIRECTORY / "manage.css", "text/css"),
    "manage.js": (_ASSET_DIRECTORY / "manage.js", "text/javascript"),
    "editorial.js": (_ASSET_DIRECTORY / "editorial.js", "text/javascript"),
    "distribution.js": (_ASSET_DIRECTORY / "distribution.js", "text/javascript"),
    "users.js": (_ASSET_DIRECTORY / "users.js", "text/javascript"),
    "profile.js": (_ASSET_DIRECTORY / "profile.js", "text/javascript"),
    "password-setup.js": (_ASSET_DIRECTORY / "password-setup.js", "text/javascript"),
    "sources.js": (_ASSET_DIRECTORY / "sources.js", "text/javascript"),
    "platforms.js": (_ASSET_DIRECTORY / "platforms.js", "text/javascript"),
    "tags.js": (_ASSET_DIRECTORY / "tags.js", "text/javascript"),
    "reports.js": (_ASSET_DIRECTORY / "reports.js", "text/javascript"),
    "ui.js": (_ASSET_DIRECTORY / "ui.js", "text/javascript"),
}


def _login_url(section: str | None) -> str:
    return f"/manage/login?section={section}" if section in _SECTIONS else "/manage/login"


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
                "login_destination": f"/manage/{section}" if section in _SECTIONS else "/manage",
            },
            headers=_HEADERS,
        )

    @router.get("")
    @router.get("/{section}")
    async def manage(request: Request, section: str | None = None) -> Response:
        if section == "approvals":
            query = request.url.query
            destination = f"/manage/posts?{query}" if query else "/manage/posts"
            return RedirectResponse(destination, status_code=303, headers=_HEADERS)
        if section is not None and section not in _SECTIONS:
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

        sections = {}
        for name, (label, action) in _SECTIONS.items():
            try:
                if action is not None:
                    authorize(principal, action)
            except AuthorizationError:
                continue
            sections[name] = label
        page = section or next(iter(sections), None)
        allowed = page in sections
        return templates.TemplateResponse(
            request,
            "manage.html",
            {
                "title": sections[page] if page is not None and allowed else "Доступ к управлению",
                "page": page if allowed else "forbidden",
                "sections": sections,
                "login": principal.login,
                "roles": _ROLES,
                "login_url": _login_url(section),
                "csrf_cookie": CSRF_COOKIE,
                "csrf_header": CSRF_HEADER,
            },
            status_code=200 if allowed else 403,
            headers=_HEADERS,
        )

    return router
