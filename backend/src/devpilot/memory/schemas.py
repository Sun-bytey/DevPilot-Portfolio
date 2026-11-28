import re
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class MemoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["preference", "project_rule"] = "preference"
    content: str = Field(min_length=1, max_length=1000)

    @field_validator("content")
    @classmethod
    def safe_content(cls, value: str) -> str:
        if re.search(
            r"密码|口令|访问令牌|api[_ -]?key|password|bearer\s|sk-[A-Za-z0-9]{12}|-----BEGIN",
            value,
            re.I,
        ):
            raise ValueError("记忆不能保存密码、密钥或访问令牌。")
        return value


class MemoryUpdate(MemoryCreate):
    expected_revision: int = Field(ge=1)


class MemoryDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)


class MemorySummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    space_id: UUID
    kind: str
    content: str
    status: str
    revision: int
    confirmed_at: datetime | None
    source_run_id: UUID | None
    created_at: datetime


class MemoryList(BaseModel):
    items: list[MemorySummary]
    memory_revision: int
    next_cursor: str | None = None


class MemoryProposals(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[MemoryCreate] = Field(max_length=3)


class ConversationDigest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str = Field(min_length=1, max_length=1600)
    version_conditions: list[str] = Field(max_length=8)
    unresolved_questions: list[str] = Field(max_length=8)
    evidence_ids: list[str] = Field(max_length=40)

    @field_validator("version_conditions", "unresolved_questions", "evidence_ids")
    @classmethod
    def bounded_items(cls, values: list[str]) -> list[str]:
        if any(len(value) > 300 for value in values):
            raise ValueError("摘要条目过长。")
        return values
