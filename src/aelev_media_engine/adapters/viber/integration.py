from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.publication import PublicationIntegration, read_accounts
from aelev_media_engine.adapters.viber.control import (
    VIBER_ADAPTER_KEY,
    ViberControlAccount,
    ViberControlPublisher,
    viber_control_text,
)
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.security.credentials import CredentialVault

_CONFIGURATION = "AELEV_MEDIA_VIBER_CHANNELS_JSON"
_CHANNELS = TypeAdapter(list[ViberControlAccount])


def load_publication(
    sessions: async_sessionmaker[AsyncSession], image_storage: ImageStorage | None
) -> PublicationIntegration | None:
    channels = read_accounts(_CONFIGURATION, _CHANNELS)
    if not channels:
        return None
    return PublicationIntegration(
        VIBER_ADAPTER_KEY,
        control=ViberControlPublisher(channels, CredentialVault.from_environment(), sessions),
        validate_control=viber_control_text,
        control_lookup=False,
    )
