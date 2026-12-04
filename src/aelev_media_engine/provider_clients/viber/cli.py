from os import environ

from pydantic import SecretStr

from aelev_media_engine.cli_support import provider_token
from aelev_media_engine.provider_clients.viber.channel import ViberChannel, discover_viber_channel


async def confirmed_viber_channel(channel_name: str) -> tuple[ViberChannel, SecretStr]:
    configured = environ.get("AELEV_MEDIA_VIBER_CHANNEL_TOKEN", "").strip()
    token = SecretStr(configured) if configured else provider_token("токен канала Viber")
    channel = await discover_viber_channel(token)
    if channel.name.casefold() != channel_name.strip().casefold():
        raise ValueError("Название канала Viber отличается от указанного")
    return channel, token
