from collections.abc import Sequence
from typing import Literal
from uuid import UUID

from aelev_media_engine.editorial.image_api import DraftImageView
from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.development_queue import DEFAULT_DEVELOPMENT_TAG


def append_publication_tags(text: str, tags: Sequence[str]) -> str:
    return f"{text}\n\n{' '.join(tags)}" if tags else text


def automatic_delivery_request(
    draft: Draft,
    route: ControlRoute,
    *,
    attempt_id: UUID,
    title: str | None,
    text: str,
    image: DraftImageView | None,
) -> AutomaticDeliveryRequest:
    source_attribution: Literal["link", "forward"] | None = None
    if draft.kind is MaterialKind.EXTERNAL:
        source_attribution = "forward" if draft.attribution == "forward" else "link"
    return AutomaticDeliveryRequest(
        attempt_id=attempt_id,
        route_id=route.id,
        destination_id=route.destination_id,
        destination_url=route.destination_url,
        language=route.language,
        credential_ref=route.credential_ref,
        title=title,
        text=text,
        image=image,
        source_url=draft.source_url,
        source_attribution=source_attribution,
        editorial_tag=DEFAULT_DEVELOPMENT_TAG if draft.kind is MaterialKind.DEVELOPMENT else None,
        tags=tuple(draft.tags or ()),
    )
