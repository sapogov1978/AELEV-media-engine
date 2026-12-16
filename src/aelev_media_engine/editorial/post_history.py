"""Какие посты удалённых источников остаются только в истории выпуска."""

from sqlalchemy import ColumnElement, func, select

from aelev_media_engine.editorial.models import Draft, DraftImage, DraftRevision, MaterialKind
from aelev_media_engine.publication.models import PublicationApproval, PublicationSchedule
from aelev_media_engine.sources.models import Source, SourceHistory


def published_link_before_removal() -> ColumnElement[bool]:
    """Учитывать разовую ссылку только для показа. Удаление по адресу запрещено."""
    from aelev_media_engine.publication.automatic_models import (
        AutomaticDeliveryAttempt,
        AutomaticDeliveryIntent,
        automatic_publication_time,
    )

    # Сравниваем точное имя канала на дату удаления. В частности, "_" не маска LIKE.
    channel = func.substring(
        func.lower(Draft.source_url), r"^(https://t\.me/[a-z0-9_]+)/[1-9][0-9]*$"
    )
    removed_at = SourceHistory.occurred_at
    # У пары «согласование, назначение» один запрос и одна попытка доставки.
    # Незавершённые отправки и частичный выпуск оставляем в работе.
    sent = (
        select(func.count())
        .select_from(AutomaticDeliveryIntent)
        .join(
            AutomaticDeliveryAttempt,
            AutomaticDeliveryAttempt.intent_id == AutomaticDeliveryIntent.id,
        )
        .where(
            AutomaticDeliveryIntent.approval_id == PublicationApproval.id,
            AutomaticDeliveryAttempt.state == "published",
            automatic_publication_time() <= removed_at,
        )
        .correlate(PublicationApproval, SourceHistory)
        .scalar_subquery()
    )
    targets = func.jsonb_array_length(PublicationApproval.targets)
    history = (
        select(SourceHistory.source_id)
        .join(Source, Source.id == SourceHistory.source_id)
        .join(PublicationSchedule, PublicationSchedule.draft_id == Draft.id)
        .join(PublicationApproval, PublicationApproval.id == PublicationSchedule.approval_id)
        .where(
            Source.adapter == "telegram",
            Source.kind == "external",
            SourceHistory.action == "archived",
            SourceHistory.settings["unpublished_removed"].as_boolean().is_(True),
            func.lower(SourceHistory.settings["url"].as_string()) == channel,
            removed_at >= Draft.created_at,
            targets > 0,
            sent == targets,
            ~select(DraftRevision.id)
            .where(DraftRevision.draft_id == Draft.id, DraftRevision.created_at > removed_at)
            .correlate(Draft, SourceHistory)
            .exists(),
            ~select(DraftImage.id)
            .where(DraftImage.draft_id == Draft.id, DraftImage.created_at > removed_at)
            .correlate(Draft, SourceHistory)
            .exists(),
        )
        .correlate(Draft)
        .exists()
    )
    return (Draft.kind == MaterialKind.EXTERNAL) & Draft.source_revision_id.is_(None) & history
