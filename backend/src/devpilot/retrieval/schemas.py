from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class RetrievalConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["vector", "hybrid", "hybrid_rerank"] = "hybrid"
    top_k: int = Field(default=8, ge=1, le=8)
    context_tokens: int = Field(default=6000, ge=128, le=6000)


class SearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=2000)
    product_version: str | None = Field(default=None, max_length=100)
    config: RetrievalConfig = Field(default_factory=RetrievalConfig)

    @field_validator("query", "product_version")
    @classmethod
    def normalize(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("查询或业务版本不能为空")
        return value.strip() if value else value


class SearchHit(BaseModel):
    chunk_id: UUID
    document_id: UUID
    version_id: UUID
    title: str
    version_no: int
    applicable_versions: list[str]
    heading_path: list[str]
    locator: dict[str, Any]
    source_spans: list[dict[str, Any]]
    excerpt: str
    content_hash: str
    score: float
    tokens: int


class SearchResult(BaseModel):
    hits: list[SearchHit]
    manifest: dict[str, Any]
    warnings: list[str] = Field(default_factory=list)
    cache_hit: bool = False
    duration_ms: float = 0
