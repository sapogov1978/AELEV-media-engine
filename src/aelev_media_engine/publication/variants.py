"""Текст одного материала для конкретного назначения."""

import json
import re
from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.adapters.account_fields import PublishedTextFormat
from aelev_media_engine.adapters.publication import account_setups
from aelev_media_engine.editorial.image_api import DraftImageView
from aelev_media_engine.editorial.models import Draft, Language
from aelev_media_engine.editorial.service import ensure_draft_review_available
from aelev_media_engine.jobs import enqueue, utc_now
from aelev_media_engine.publication.automatic_content import automatic_delivery_request
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.models import PublicationVariant
from aelev_media_engine.publication.registry import PublicationConflict
from aelev_media_engine.publication.schemas import (
    DestinationText,
    PublicationPreview,
    PublicationSource,
    PublicationText,
    Target,
)
from aelev_media_engine.security.access import Action, Principal, authorize, record_audit

VARIANT_JOB = "publication.shorten"
type Formatter = Callable[[AutomaticDeliveryRequest], PublishedTextFormat]


def protected_links(text: str) -> set[str]:
    urls = set()
    for match in re.findall(r"""https?://[^\s<>"«»]+""", text, flags=re.IGNORECASE):
        url = match.rstrip(".,;:!?")
        for start, end in (("(", ")"), ("[", "]"), ("{", "}")):
            while url.endswith(end) and url.count(end) > url.count(start):
                url = url[:-1]
        urls.add(url)
    return urls


def variant_formatters(keys: set[str]) -> dict[str, Formatter]:
    if not keys:
        return {}
    return {
        key: setup.preview_format
        for key, setup in account_setups().items()
        if key in keys and setup.preview_format is not None
    }


async def destination_texts(
    session: AsyncSession,
    draft: Draft,
    targets: list[Target],
    routes: dict[UUID, ControlRoute],
    languages: dict[Language, PublicationText],
    image: DraftImageView | None,
    source: PublicationSource | None,
) -> list[DestinationText]:
    formatters = variant_formatters({route.adapter_key for route in routes.values()})
    rows = []
    for target in targets:
        route = routes.get(target.destination_id)
        localized = languages[target.language]
        if not route or not localized.text or not (render := formatters.get(route.adapter_key)):
            continue
        request = automatic_delivery_request(
            draft,
            route,
            attempt_id=UUID(int=0),
            title=localized.title,
            text=localized.text,
            image=image,
            source=source,
        )
        reason = None
        try:
            full = render(request)
        except ValueError as exc:
            full = PublishedTextFormat("", 0, 0, "")
            reason = str(exc)
        key = sha256(
            json.dumps(
                [
                    str(draft.id),
                    str(target.destination_id),
                    str(target.revision_id),
                    route.adapter_key,
                    route.destination_url,
                    target.language,
                    request.title,
                    request.text,
                    full.text,
                    str(image.id) if image else None,
                    full.maximum,
                    full.used,
                    full.unit,
                    full.format_version,
                ],
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        state = "invalid" if reason else "fits"
        shown = full
        if full.used > full.maximum:
            state = "over_limit"
            required = protected_links(f"{request.title or ''} {request.text}")
            try:
                minimum = render(
                    replace(request, title=None, text=" ".join(sorted(required)) or "a")
                )
            except ValueError:
                minimum = None
            if minimum and minimum.used > minimum.maximum:
                reason = "Ссылки и теги превышают лимит площадки. Измените исходный материал."
                state = "invalid"
            else:
                saved = await session.get(PublicationVariant, key, populate_existing=True)
                if saved is not None:
                    candidate = replace(request, title=saved.title, text=saved.text)
                    try:
                        measured = render(candidate)
                    except ValueError:
                        measured = None
                    if measured and measured.used <= measured.maximum:
                        request, shown = candidate, measured
                        state = "approved" if saved.approved_by else "proposed"
        rows.append(
            DestinationText.model_validate(
                dict(
                    destination_id=target.destination_id,
                    platform_name=target.platform_name,
                    language=target.language,
                    fingerprint=key,
                    title=request.title,
                    text=request.text,
                    rendered=shown.text,
                    used=shown.used,
                    maximum=shown.maximum,
                    unit=shown.unit,
                    state=state,
                    reason=reason,
                )
            )
        )
    return rows


async def queue_overlong_texts(session: AsyncSession, preview: PublicationPreview) -> None:
    if not preview.variants_allowed:
        return
    for item in preview.destination_texts:
        if item.state == "over_limit":
            await enqueue(
                session,
                kind=VARIANT_JOB,
                idempotency_key=item.fingerprint,
                payload={
                    "draft_id": str(preview.draft_id),
                    "destination_id": str(item.destination_id),
                    "fingerprint": item.fingerprint,
                },
                now=utc_now(),
            )


async def save_variant(
    session: AsyncSession,
    draft: Draft,
    preview: PublicationPreview,
    item: DestinationText,
    title: str | None,
    text: str,
    *,
    editor_id: UUID | None,
    preview_only: bool = False,
) -> DestinationText:
    target = next(t for t in preview.targets if t.destination_id == item.destination_id)
    from aelev_media_engine.publication.approval import _qualified_routes
    from aelev_media_engine.publication.models import Platform

    platform = await session.get_one(Platform, target.platform_id)
    route = (await _qualified_routes(session, [platform])).get(target.destination_id)
    render = variant_formatters({route.adapter_key}).get(route.adapter_key) if route else None
    if route is None or render is None:
        raise PublicationConflict("Маршрут изменился. Откройте предпросмотр заново.")
    request = automatic_delivery_request(
        draft,
        route,
        attempt_id=UUID(int=0),
        title=title,
        text=text,
        image=preview.image,
        source=preview.source,
    )
    try:
        formatted = render(request)
    except ValueError as exc:
        raise PublicationConflict(str(exc)) from exc
    full = preview.languages[item.language]
    result = item.model_copy(
        update={
            "title": title,
            "text": text,
            "rendered": formatted.text,
            "used": formatted.used,
            "state": "over_limit" if formatted.used > formatted.maximum else "proposed",
        }
    )
    if preview_only:
        return result
    if not text.strip() or formatted.used > formatted.maximum or formatted.used <= 0:
        raise PublicationConflict("Текст выходит за пределы формата площадки")
    if protected_links(f"{title or ''} {text}") != protected_links(
        f"{full.title or ''} {full.text or ''}"
    ):
        raise PublicationConflict("Сохраните ссылки согласованного текста")
    if bool(full.title) != bool(title):
        raise PublicationConflict("Сохраните заголовок согласованного текста")
    saved = await session.get(
        PublicationVariant, item.fingerprint, with_for_update=True, populate_existing=True
    )
    if saved and saved.approved_by:
        if saved.title != title or saved.text != text:
            raise PublicationConflict("Этот вариант уже согласован")
        return result.model_copy(update={"state": "approved"})
    if saved is None:
        session.add(
            PublicationVariant(
                fingerprint=item.fingerprint,
                draft_id=draft.id,
                destination_id=item.destination_id,
                title=title,
                text=text,
                approved_by=editor_id,
            )
        )
    else:
        saved.title, saved.text, saved.approved_by = title, text, editor_id
    await session.flush()
    return result.model_copy(update={"state": "approved" if editor_id else "proposed"})


async def approve_destination_text(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    destination_id: UUID,
    *,
    fingerprint: str,
    title: str | None,
    text: str,
    preview_only: bool = False,
) -> DestinationText:
    from aelev_media_engine.publication.approval import get_preview

    authorize(principal, Action.APPROVE_PUBLICATION)
    preview = await get_preview(session, principal, draft_id, lock_for_release=True)
    if not preview_only:
        await ensure_draft_review_available(session, principal, draft_id)
    item = next((v for v in preview.destination_texts if v.destination_id == destination_id), None)
    if item is None or item.fingerprint != fingerprint or item.state in {"fits", "invalid"}:
        raise PublicationConflict("Текст или назначение изменились. Откройте актуальный вариант.")
    draft = await session.get_one(Draft, draft_id)
    if draft.archived_at or not preview.variants_allowed:
        raise PublicationConflict("Сначала согласуйте исходный текст и дождитесь отбора материала.")
    saved = await save_variant(
        session,
        draft,
        preview,
        item,
        title,
        text,
        editor_id=principal.actor_id,
        preview_only=preview_only,
    )
    if not preview_only and item.state != "approved":
        record_audit(
            session,
            actor_id=principal.actor_id,
            subject_id=draft_id,
            action="publication.variant_approved",
            now=utc_now(),
        )
    return saved


async def prepare_review_variants(session: AsyncSession, draft_id: UUID, review_id: UUID) -> None:
    from aelev_media_engine.editorial.review_models import EditorialReview
    from aelev_media_engine.publication.approval import get_preview
    from aelev_media_engine.security.access import permits, principal_for_actor
    from aelev_media_engine.security.models import Actor

    keys = set(
        await session.scalars(
            select(ControlRoute.adapter_key)
            .where(ControlRoute.qualified_at.is_not(None))
            .distinct()
        )
    )
    if not variant_formatters(keys):
        return
    actor = await session.scalar(
        select(Actor)
        .join(EditorialReview, EditorialReview.editor_id == Actor.id)
        .where(EditorialReview.id == review_id, EditorialReview.draft_id == draft_id, Actor.enabled)
    )
    if actor is None:
        return
    principal = await principal_for_actor(session, actor)
    if permits(principal, Action.APPROVE_PUBLICATION):
        preview = await get_preview(session, principal, draft_id)
        await queue_overlong_texts(session, preview)
