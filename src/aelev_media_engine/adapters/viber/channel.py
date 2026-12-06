import json
from dataclasses import dataclass, field

from pydantic import SecretStr

from aelev_media_engine.adapters.viber.transport import request_viber_channel_info
from aelev_media_engine.security.credentials import CredentialScope
from aelev_media_engine.security.egress import ExternalRequestError

VIBER_PROVIDER = "viber"


@dataclass(frozen=True, slots=True)
class ViberChannel:
    id: str
    name: str
    sender_ids: tuple[str, ...] = field(repr=False)
    subscribers: int | None = None

    @property
    def scope(self) -> CredentialScope:
        return viber_channel_scope(self.id)


def viber_channel_scope(channel_id: str) -> CredentialScope:
    return CredentialScope.for_hashed_account(VIBER_PROVIDER, channel_id, "publish")


async def _read_channel_info(token: SecretStr) -> dict[str, object]:
    try:
        response = await request_viber_channel_info(token)
        result = json.loads(response.body) if response.status_code == 200 else None
    except (ExternalRequestError, ValueError):
        raise ValueError("Не удалось получить ответ Viber") from None
    if not isinstance(result, dict) or type(status := result.get("status")) is not int:
        raise ValueError("Viber вернул некорректный ответ")
    if status != 0:
        raise ValueError(f"Viber отклонил get_account_info. Код {status}.")
    return result


async def discover_viber_channel(token: SecretStr) -> ViberChannel:
    result = await _read_channel_info(token)
    channel_id = result.get("Id") or result.get("id")
    name = result.get("chat_hostname") or result.get("name")
    members = result.get("members")
    if not isinstance(channel_id, str) or not channel_id or not isinstance(name, str) or not name:
        raise ValueError("Viber не вернул сведения о канале")
    if not isinstance(members, list):
        raise ValueError("Viber не вернул список отправителей")
    sender_ids = tuple(
        dict.fromkeys(
            row["id"]
            for row in members
            if isinstance(row, dict)
            and row.get("role") == "superadmin"
            and isinstance(row.get("id"), str)
            and row["id"]
        )
    )
    if not sender_ids:
        raise ValueError("Viber не подтвердил отправителя с ролью суперадминистратора")
    count = result.get("subscribers_count")
    subscribers = count if type(count) is int and 0 <= count < 2**63 else None
    return ViberChannel(channel_id, name, sender_ids, subscribers)
