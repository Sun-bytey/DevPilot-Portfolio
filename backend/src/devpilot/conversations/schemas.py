from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class ConversationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(default="新的资料问答", min_length=1, max_length=120)


class ConversationUpdate(ConversationCreate):
    expected_revision: int = Field(ge=1)


class ConversationSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    space_id: UUID
    title: str
    revision: int
    context_revision: int
    created_at: datetime


class ConversationList(BaseModel):
    items: list[ConversationSummary]
    next_cursor: str | None = None


class ConversationDetail(ConversationSummary):
    messages: list[dict[str, Any]]
    next_cursor: str | None = None
    summary: dict[str, Any] | None = None
    summary_source_manifest: dict[str, Any] = Field(default_factory=dict)
    context_start_message_id: UUID | None = None


class ContextClear(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_context_revision: int = Field(ge=1)
