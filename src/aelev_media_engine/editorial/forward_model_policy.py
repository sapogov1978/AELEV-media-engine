import re
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial_bot.models import ForwardedPost
from aelev_media_engine.sources.models import Source, SourceRevision
from aelev_media_engine.sources.schemas import SourceKind, SourceOperation
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
    require_source_permission,
)

type ForwardSourcePolicy = tuple[tuple[UUID, int], ...]

_VERIFIED_WEB_POST = re.compile(r"https://t\.me/[a-z][a-z0-9_]{3,31}/[1-9][0-9]{0,9}")


async def forwarded_source_policy(
    session: AsyncSession,
    post: ForwardedPost,
    url: str,
    *,
    operation: SourceOperation = SourceOperation.MODEL,
) -> ForwardSourcePolicy | None:
    channel_url, separator, message = url.rpartition("/")
    username = channel_url.rsplit("/", 1)[-1]
    if url != post.url or not separator or not username:
        return None
    identifiers = [f"@{username}"]
    revisions = [message]
    if post.delivery_id is None:
        # Веб-приём сохраняет дату и канонический адрес из публичной карточки.
        if (
            post.origin_chat_id is not None
            or post.origin_message_id is not None
            or post.published_at > post.received_at
            or _VERIFIED_WEB_POST.fullmatch(url) is None
        ):
            return None
    else:
        if (
            post.origin_chat_id is None
            or post.origin_message_id is None
            or url != f"https://t.me/{username}/{post.origin_message_id}"
        ):
            return None
        identifiers.append(str(post.origin_chat_id))
        revisions.append(f"{post.origin_chat_id}:{message}")
    sources = await session.scalars(
        select(Source)
        .where(
            Source.kind == SourceKind.EXTERNAL,
            or_(
                (Source.adapter == "telegram") & Source.external_id.in_(identifiers),
                Source.url.in_((url, channel_url)),
            ),
        )
        .order_by(Source.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    versions = []
    for source in sources:
        revision = await session.scalar(
            select(SourceRevision)
            .where(
                SourceRevision.source_id == source.id,
                or_(
                    SourceRevision.url == url,
                    SourceRevision.external_id.in_(revisions),
                ),
            )
            .order_by(SourceRevision.observation_number.desc())
            .limit(1)
        )
        if revision is not None and (
            revision.telegram_protected_content
            or (revision.published_at is not None and revision.published_at != post.published_at)
        ):
            return None
        try:
            await require_source_permission(
                session,
                source.id,
                operation,
                source_revision_id=revision.id if revision is not None else None,
                expected_version=source.policy_version,
            )
        except (SourceConflict, SourceNotFound, SourcePermissionDenied):
            return None
        versions.append((source.id, source.policy_version))
    return tuple(versions)


async def draft_forwarded_source_policy(
    session: AsyncSession,
    *,
    request_id: UUID,
    source_url: str | None,
    article_url: str | None = None,
    operation: SourceOperation = SourceOperation.MODEL,
) -> ForwardSourcePolicy | None:
    if source_url is None:
        return ()
    post = await session.get(ForwardedPost, request_id)
    if post is None:
        return ()
    policy = await forwarded_source_policy(session, post, source_url, operation=operation)
    if policy is None or article_url is None:
        return policy
    article_policy = await linked_article_source_policy(session, article_url)
    return None if article_policy is None else policy + article_policy


async def linked_article_source_policy(
    session: AsyncSession, article_url: str
) -> ForwardSourcePolicy | None:
    matching_revision = (
        select(SourceRevision.id)
        .where(SourceRevision.source_id == Source.id, SourceRevision.url == article_url)
        .exists()
    )
    sources = await session.scalars(
        select(Source)
        .where(
            Source.kind == SourceKind.EXTERNAL, or_(Source.url == article_url, matching_revision)
        )
        .order_by(Source.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    versions = []
    for source in sources:
        revision_id = await session.scalar(
            select(SourceRevision.id)
            .where(SourceRevision.source_id == source.id, SourceRevision.url == article_url)
            .order_by(SourceRevision.observation_number.desc(), SourceRevision.id)
            .limit(1)
        )
        for operation in (SourceOperation.STORE, SourceOperation.MODEL):
            try:
                await require_source_permission(
                    session,
                    source.id,
                    operation,
                    source_revision_id=revision_id,
                    expected_version=source.policy_version,
                )
            except (SourceConflict, SourceNotFound, SourcePermissionDenied):
                return None
        versions.append((source.id, source.policy_version))
    return tuple(versions)
