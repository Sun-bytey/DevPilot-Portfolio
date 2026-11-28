from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from devpilot.db import Base


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("id", "space_id", name="uq_documents_id_space"),
        ForeignKeyConstraint(
            ["id", "current_version_id"],
            ["document_versions.document_id", "document_versions.id"],
            name="fk_document_current_version",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        ForeignKeyConstraint(
            ["id", "requested_version_id"],
            ["document_versions.document_id", "document_versions.id"],
            name="fk_document_requested_version",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        CheckConstraint("revision > 0 AND next_version_no > 0", name="ck_document_counters"),
        Index("ix_documents_space_created", "space_id", "created_at", "id"),
        Index(
            "uq_documents_seed_key",
            "space_id",
            text("(metadata ->> 'seed_key')"),
            unique=True,
            postgresql_where=text("metadata ->> 'seed_key' IS NOT NULL"),
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id"))
    title: Mapped[str] = mapped_column(String(200))
    current_version_id: Mapped[UUID | None] = mapped_column(nullable=True)
    requested_version_id: Mapped[UUID | None] = mapped_column(nullable=True)
    next_version_no: Mapped[int] = mapped_column(default=1, server_default="1")
    details: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, default=dict, server_default="{}"
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revision: Mapped[int] = mapped_column(default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class EmbeddingVector(Vector):
    cache_ok = True

    def get_col_spec(self, **kwargs: Any) -> str:
        return "public.VECTOR(512)"


class Chunk(Base):
    __tablename__ = "chunks"
    tokenizer_version: Mapped[str | None] = mapped_column(String(100), nullable=True)
    __table_args__ = (
        UniqueConstraint("version_id", "ordinal", name="uq_chunk_ordinal"),
        CheckConstraint("ordinal >= 0 AND tokens > 0 AND tokens <= 510", name="ck_chunk_tokens"),
        Index("ix_chunks_space_version", "space_id", "version_id"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id"))
    version_id: Mapped[UUID] = mapped_column(ForeignKey("document_versions.id"))
    ordinal: Mapped[int] = mapped_column()
    text: Mapped[str] = mapped_column(Text)
    text_hash: Mapped[str] = mapped_column(String(64))
    heading_path: Mapped[list[str]] = mapped_column(JSONB)
    locator: Mapped[dict[str, Any]] = mapped_column(JSONB)
    source_spans: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    applicable_versions: Mapped[list[str]] = mapped_column(JSONB)
    tokens: Mapped[int] = mapped_column()
    tokens_json: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    language: Mapped[str | None] = mapped_column(String(64), nullable=True)
    continued_from: Mapped[int | None] = mapped_column(nullable=True)
    parser_version: Mapped[str] = mapped_column(String(100))
    chunker_version: Mapped[str] = mapped_column(String(100))
    embedding_profile: Mapped[str] = mapped_column(String(200))
    embedding: Mapped[Any] = mapped_column(EmbeddingVector(512), nullable=False)


class DocumentVersion(Base):
    __tablename__ = "document_versions"
    __table_args__ = (
        UniqueConstraint("document_id", "version_no", name="uq_document_version_no"),
        UniqueConstraint("document_id", "id", name="uq_document_version_identity"),
        CheckConstraint("version_no > 0 AND size_bytes > 0", name="ck_document_version_size"),
        CheckConstraint(
            "index_status IN ('pending','parsing','embedding','ready','failed','discarded')",
            name="ck_document_index_status",
        ),
        Index("ix_document_versions_document", "document_id", "version_no"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id"))
    version_no: Mapped[int] = mapped_column()
    filename: Mapped[str] = mapped_column(String(200))
    size_bytes: Mapped[int] = mapped_column()
    sha256: Mapped[str] = mapped_column(String(64))
    object_key: Mapped[str] = mapped_column(String(200), unique=True)
    mime: Mapped[str] = mapped_column(String(40))
    applicable_versions: Mapped[list[str]] = mapped_column(JSONB)
    index_status: Mapped[str] = mapped_column(
        String(20), default="pending", server_default="pending"
    )
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    warnings: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    parser_version: Mapped[str] = mapped_column(String(100))
    chunker_version: Mapped[str] = mapped_column(String(100))
    embedding_profile: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
