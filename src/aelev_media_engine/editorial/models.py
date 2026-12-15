from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base
from aelev_media_engine.editorial.language_tags import LANGUAGE_LENGTH, LanguageColumn
from aelev_media_engine.editorial.language_tags import Language as Language
from aelev_media_engine.editorial.language_tags import MaterialLanguage as MaterialLanguage


class MaterialKind(StrEnum):
    OWN = "own"
    EXTERNAL = "external"
    DEVELOPMENT = "development"


_LANGUAGE_TYPE = LanguageColumn()
_KIND_TYPE = Enum(
    MaterialKind,
    values_callable=lambda enum: [item.value for item in enum],
    native_enum=False,
    length=16,
)


class EditorialLanguageSettings(Base):
    __tablename__ = "editorial_language_settings"
    __table_args__ = (
        CheckConstraint("id", name="ck_editorial_language_settings_singleton"),
        CheckConstraint("cardinality(languages) > 0", name="ck_editorial_languages_nonempty"),
        CheckConstraint("version > 0", name="ck_editorial_language_settings_version"),
    )

    id: Mapped[bool] = mapped_column(primary_key=True)
    languages: Mapped[list[str]] = mapped_column(ARRAY(String(LANGUAGE_LENGTH)))
    version: Mapped[int]


class EditorialTag(Base):
    __tablename__ = "editorial_tags"
    __table_args__ = (UniqueConstraint("name_key", name="uq_editorial_tags_name_key"),)

    id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(65))
    name_key: Mapped[str] = mapped_column(String(193))


class Draft(Base):
    __tablename__ = "editorial_drafts"
    __table_args__ = (
        UniqueConstraint("owner_id", "request_id", name="uq_editorial_drafts_request"),
        CheckConstraint("version > 0", name="ck_editorial_drafts_version"),
        CheckConstraint(
            "kind = 'own' OR NOT author_approved", name="ck_editorial_drafts_author_approved"
        ),
        CheckConstraint(
            "jsonb_array_length(tags) IN (0, 2, 3, 4, 5)", name="ck_editorial_drafts_tag_count"
        ),
        CheckConstraint(
            "octet_length(request_fingerprint) = 32", name="ck_editorial_drafts_fingerprint"
        ),
        CheckConstraint(
            "kind = 'external' OR (material_language IS NULL AND article_url IS NULL)",
            name="ck_editorial_drafts_external_language",
        ),
        CheckConstraint(
            "attribution IS NULL OR attribution IN ('link', 'forward')",
            name="ck_editorial_drafts_attribution",
        ),
        CheckConstraint(
            "(kind = 'own' AND source_revision_id IS NULL AND source_url IS NULL "
            "AND source_name IS NULL AND published_at IS NULL "
            "AND reader_impact IS NULL AND attribution IS NULL) OR "
            "(kind = 'external' AND source_url IS NOT NULL AND reader_impact IS NULL "
            "AND (attribution IS DISTINCT FROM 'forward' OR source_revision_id IS NOT NULL)) OR "
            "(kind = 'development' AND source_revision_id IS NOT NULL AND source_url IS NOT NULL "
            "AND reader_impact IS NOT NULL AND length(reader_impact) BETWEEN 1 AND 2000 "
            "AND attribution IS NULL)",
            name="ck_editorial_drafts_origin",
        ),
        Index("ix_editorial_drafts_created", "created_at", "id"),
        Index("ix_editorial_drafts_owner_created", "owner_id", "created_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    owner_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"))
    kind: Mapped[MaterialKind] = mapped_column(_KIND_TYPE)
    language: Mapped[Language] = mapped_column(_LANGUAGE_TYPE)
    version: Mapped[int]
    # Legacy field name for the own-post workflow with fact-checking on request.
    author_approved: Mapped[bool] = mapped_column(server_default=false())
    editor_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    tags: Mapped[list[str]] = mapped_column(JSONB, server_default=sql_text("'[]'::jsonb"))
    excluded_development_channels: Mapped[list[UUID]] = mapped_column(
        ARRAY(Uuid), server_default=sql_text("'{}'::uuid[]")
    )
    source_revision_id: Mapped[UUID | None] = mapped_column(ForeignKey("source_revisions.id"))
    source_url: Mapped[str | None] = mapped_column(String(2048))
    article_url: Mapped[str | None] = mapped_column(String(2048))
    material_language: Mapped[MaterialLanguage | None] = mapped_column(_LANGUAGE_TYPE)
    working_languages: Mapped[list[str]] = mapped_column(
        ARRAY(String(LANGUAGE_LENGTH)), server_default=sql_text("'{ru,sr-Latn,en}'")
    )
    release_languages: Mapped[list[str] | None] = mapped_column(ARRAY(String(LANGUAGE_LENGTH)))
    source_name: Mapped[str | None] = mapped_column(String(300))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reader_impact: Mapped[str | None] = mapped_column(Text)
    attribution: Mapped[str | None] = mapped_column(String(8))
    request_id: Mapped[UUID]
    request_fingerprint: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DraftReviewSession(Base):
    __tablename__ = "editorial_draft_review_sessions"

    draft_id: Mapped[UUID] = mapped_column(
        ForeignKey("editorial_drafts.id", ondelete="CASCADE"), primary_key=True
    )
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"))
    workspace_id: Mapped[UUID]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DraftRevision(Base):
    __tablename__ = "editorial_draft_revisions"
    __table_args__ = (
        UniqueConstraint(
            "draft_id", "language", "number", name="uq_editorial_draft_revisions_language_number"
        ),
        UniqueConstraint("draft_id", "id", name="uq_editorial_draft_revisions_draft_id"),
        ForeignKeyConstraint(
            ["draft_id", "original_revision_id"],
            ["editorial_draft_revisions.draft_id", "editorial_draft_revisions.id"],
            name="fk_editorial_draft_revisions_original",
        ),
        CheckConstraint(
            "original_revision_id IS NULL OR original_revision_id <> id",
            name="ck_editorial_draft_revisions_original",
        ),
        CheckConstraint("number > 0", name="ck_editorial_draft_revisions_number"),
        CheckConstraint(
            "length(text) BETWEEN 1 AND 100000", name="ck_editorial_draft_revisions_text"
        ),
        CheckConstraint(
            "title IS NULL OR length(title) BETWEEN 1 AND 300",
            name="ck_editorial_draft_revisions_title",
        ),
        UniqueConstraint("translation_job_id", name="uq_editorial_draft_revisions_translation"),
        CheckConstraint(
            "(translation_job_id IS NULL AND translation_provider IS NULL) OR "
            "(translation_job_id IS NOT NULL AND original_revision_id IS NOT NULL "
            "AND translation_provider IS NOT NULL AND length(translation_provider) > 0)",
            name="ck_editorial_draft_revisions_translation",
        ),
        Index("ix_editorial_draft_revisions_created", "draft_id", "created_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    draft_id: Mapped[UUID] = mapped_column(ForeignKey("editorial_drafts.id"))
    language: Mapped[Language] = mapped_column(_LANGUAGE_TYPE)
    number: Mapped[int]
    title: Mapped[str | None] = mapped_column(String(300))
    text: Mapped[str] = mapped_column(Text)
    original_revision_id: Mapped[UUID | None]
    translation_job_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("jobs.id", name="fk_editorial_draft_revisions_translation_job")
    )
    translation_provider: Mapped[str | None] = mapped_column(String(80))
    author_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DevelopmentCover(Base):
    __tablename__ = "editorial_development_cover"
    __table_args__ = (
        CheckConstraint("id", name="ck_development_cover_singleton"),
        CheckConstraint(
            "(version = 0 AND sha256 IS NULL AND size IS NULL AND author_id IS NULL) OR "
            "(version > 0 AND sha256 IS NOT NULL AND sha256 ~ '^[0-9a-f]{64}$' "
            "AND size IS NOT NULL AND size BETWEEN 1 AND 1000000 AND author_id IS NOT NULL)",
            name="ck_development_cover_content",
        ),
    )

    id: Mapped[bool] = mapped_column(primary_key=True)
    version: Mapped[int]
    sha256: Mapped[str | None] = mapped_column(String(64))
    size: Mapped[int | None]
    author_id: Mapped[UUID | None] = mapped_column(ForeignKey("actors.id"))

    @staticmethod
    def object_key(digest: str) -> str:
        return f"editorial-images/development/{digest}"


class DraftImage(Base):
    __tablename__ = "editorial_draft_images"
    __table_args__ = (
        CheckConstraint(
            "media_type IN ('image/png', 'image/jpeg')", name="ck_editorial_image_type"
        ),
        CheckConstraint("size BETWEEN 1 AND 5242880", name="ck_editorial_image_size"),
        CheckConstraint("draft_version > 1", name="ck_editorial_image_version"),
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_editorial_image_digest"),
        Index("ix_editorial_images_draft", "draft_id"),
        Index(
            "uq_editorial_images_current",
            "draft_id",
            unique=True,
            postgresql_where=sql_text("active"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    draft_id: Mapped[UUID] = mapped_column(ForeignKey("editorial_drafts.id"))
    author_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"))
    media_type: Mapped[str] = mapped_column(String(10))
    size: Mapped[int]
    sha256: Mapped[str] = mapped_column(String(64))
    draft_version: Mapped[int]
    active: Mapped[bool]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    shared_cover: Mapped[bool] = mapped_column(server_default=false())

    @property
    def object_key(self) -> str:
        if self.shared_cover:
            return DevelopmentCover.object_key(self.sha256)
        return f"editorial-images/{self.draft_id}/{self.sha256}"
