"""Формы личного чата. Telegram подписывает данные запуска каждой формы."""

import hashlib
import hmac
import json
from datetime import datetime, timedelta
from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import read_json_request
from aelev_media_engine.editorial_bot.menu import COMMANDS, MenuSection
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import Action, permits, resolve_telegram_actor
from aelev_media_engine.security.sessions import issue_bearer_token, take_authentication_slots
from aelev_media_engine.setup_components import GROUPS
from aelev_media_engine.web import _DIRECTORY, _HEADERS, _ROLES

_MAX_AGE = timedelta(minutes=5)
_HEADERS_FORM = {
    **_HEADERS,
    "Content-Security-Policy": _HEADERS["Content-Security-Policy"]
    .replace(
        "frame-ancestors 'none'",
        "frame-ancestors https://web.telegram.org https://*.web.telegram.org",
    )
    .replace("img-src 'self'", "img-src 'self' blob:"),
}


class Launch(BaseModel):
    init_data: SecretStr = Field(max_length=8192)


def verified_launch(data: str, token: SecretStr, now: datetime) -> tuple[int, str]:
    denied = HTTPException(401, "Откройте форму заново из личного чата с ботом.")
    try:
        pairs = parse_qsl(data, strict_parsing=True, keep_blank_values=True, max_num_fields=32)
        fields = dict(pairs)
        if len(pairs) != len(fields):
            raise ValueError
        provided = fields.pop("hash")
        check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
        secret = hmac.digest(b"WebAppData", token.get_secret_value().encode(), "sha256")
        if not hmac.compare_digest(
            hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), provided
        ):
            raise ValueError
        age = now.timestamp() - int(fields["auth_date"])
        user_id = json.loads(fields["user"])["id"]
        query_id = fields["query_id"]
        if type(user_id) is not int or not query_id or not -30 <= age <= _MAX_AGE.total_seconds():
            raise ValueError
    except (ValueError, KeyError, TypeError, UnicodeError, RecursionError):
        raise denied from None
    return user_id, query_id


def build_form_router(
    sessions: async_sessionmaker[AsyncSession], token: SecretStr | None
) -> APIRouter:
    router = APIRouter(prefix="/telegram/forms", include_in_schema=False)
    templates = Jinja2Templates(directory=str(_DIRECTORY / "templates"))

    def section_info(section: str) -> MenuSection:
        info = COMMANDS.get(section.replace("-", "_"))
        if info is None or section in {"approvals", "settings"} or "_" in section:
            raise HTTPException(404, "Раздел не найден")
        return info

    @router.get("/{section}")
    async def shell(request: Request, section: str) -> Response:
        info = section_info(section)
        return templates.TemplateResponse(
            request, "telegram_form.html", {"title": info.title}, headers=_HEADERS_FORM
        )

    @router.post("/{section}")
    async def open_form(section: str, request: Request) -> JSONResponse:
        info = section_info(section)
        if token is None:
            raise HTTPException(503, "Бот редакции не настроен.")
        launch = await read_json_request(
            request, Launch, invalid_detail="Некорректные данные формы."
        )
        now = utc_now()
        user_id, query = verified_launch(launch.init_data.get_secret_value(), token, now)
        if not await take_authentication_slots(
            sessions,
            [("telegram/form/" + query, 1)],
            now=now,
            window=_MAX_AGE + timedelta(minutes=1),
        ):
            raise HTTPException(401, "Откройте новую форму из чата.")
        async with sessions.begin() as session:
            principal = await resolve_telegram_actor(session, user_id, lock=True)
            if principal is None or not permits(principal, info.permission):
                raise HTTPException(403, "Нет доступа к разделу.")
            bearer = await issue_bearer_token(
                session, principal.actor_id, now=now, telegram_user_id=user_id
            )
            permissions = [action.value for action in Action if permits(principal, action)]
        page = {"installation": "settings", "adapter-requests": "platforms"}.get(section, section)
        markup = templates.env.get_template("section_content.html").render(
            page=page,
            permissions=permissions,
            roles=_ROLES,
            component_groups=GROUPS,
            telegram_form=True,
        )
        return JSONResponse(
            {"token": bearer, "page": page, "permissions": permissions, "content": markup},
            headers=_HEADERS_FORM,
        )

    return router
