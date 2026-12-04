import re
from typing import Literal

from pydantic import SecretStr

from aelev_media_engine.security.egress import (
    ExternalRequestError,
    ExternalResponse,
    request_secret_json,
)

type ViberSetupMethod = Literal["get_account_info", "set_webhook"]

_VIBER_ORIGIN = "https://chatapi.viber.com"
_VIBER_TOKEN = re.compile(r"[A-Za-z0-9_+=/-]{20,512}")


async def request_viber_setup(
    method: ViberSetupMethod, token: SecretStr, *, callback_url: str | None = None
) -> ExternalResponse:
    """Выполнить настройку канала через фиксированный адрес Viber."""
    if method not in {"get_account_info", "set_webhook"} or (method == "set_webhook") != (
        callback_url is not None
    ):
        raise ExternalRequestError("invalid_publication_request")
    fields = {"url": callback_url} if callback_url is not None else {}
    return await request_secret_json(
        _VIBER_ORIGIN,
        f"/pa/{method}",
        fields,
        token,
        credential_field="auth_token",
        token_pattern=_VIBER_TOKEN,
    )
