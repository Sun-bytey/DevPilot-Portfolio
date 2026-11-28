from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class UploadMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=200)
    applicable_versions: list[str] = Field(
        default_factory=lambda: ["*"], min_length=1, max_length=30
    )

    @field_validator("applicable_versions")
    @classmethod
    def versions(cls, value: list[str]) -> list[str]:
        result = sorted({item.strip() for item in value})
        if any(not item or len(item) > 100 for item in result) or (
            "*" in result and len(result) > 1
        ):
            raise ValueError("业务版本为 1–100 字符；通用标识 * 不与其他版本混用。")
        return result


class VersionSummary(BaseModel):
    id: UUID
    document_id: UUID
    version_no: int
    filename: str
    size_bytes: int
    sha256: str
    mime: Literal["text/markdown", "application/pdf"]
    applicable_versions: list[str]
    index_status: Literal["pending", "parsing", "embedding", "ready", "failed", "discarded"]
    error_code: str | None
    warnings: list[str]
    parser_version: str
    chunker_version: str
    embedding_profile: str
    created_at: datetime
    job_id: UUID | None = None
    total_chunks: int = 0
    indexed_chunks: int = 0


class DocumentSummary(BaseModel):
    id: UUID
    space_id: UUID
    title: str
    revision: int
    current_version_id: UUID | None
    requested_version_id: UUID | None
    next_version_no: int
    created_at: datetime
    latest_version: VersionSummary | None = None


class DocumentList(BaseModel):
    items: list[DocumentSummary]
    next_cursor: str | None = None


class VersionList(BaseModel):
    items: list[VersionSummary]
    next_cursor: int | None = None


class VersionDetail(VersionSummary):
    document: DocumentSummary


class UploadResult(BaseModel):
    document: DocumentSummary
    version: VersionSummary
    reused: bool
    job_id: UUID | None = None


class Locator(BaseModel):
    kind: Literal["markdown", "pdf"]
    line_start: int | None = None
    line_end: int | None = None
    page_start: int | None = None
    page_end: int | None = None
    paragraph_start: int | None = None
    paragraph_end: int | None = None
    char_start: int = 0
    char_end: int


class ParsedBlock(BaseModel):
    kind: Literal["heading", "paragraph", "list", "code", "html", "pdf_paragraph"]
    text: str
    heading_path: list[str]
    locator: Locator
    language: str | None = None


class ParsedDocument(BaseModel):
    blocks: list[ParsedBlock]
    warnings: list[str]
    parser_version: str


class ChunkDraft(BaseModel):
    id: UUID
    document_id: UUID
    version_id: UUID
    ordinal: int
    heading_path: list[str]
    applicable_versions: list[str]
    locator: Locator
    source_spans: list[Locator]
    text: str
    sha256: str
    tokens: int
    parser_version: str
    chunker_version: str
    language: str | None = None
    continued_from: int | None = None
