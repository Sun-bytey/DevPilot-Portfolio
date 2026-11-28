from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from devpilot.llm.usage import Attempt, Usage


class ToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: dict[str, Any]


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    role: Literal["system", "user", "assistant", "tool"]
    content: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    reasoning_content: str | None = None


class ToolDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    description: str
    parameters: dict[str, Any]


class ChatResult(BaseModel):
    content: str | None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    structured: dict[str, Any] | None = None
    reasoning_content: str | None = None
    finish_reason: str
    provider_request_id: str | None = None
    usage: Usage = Field(default_factory=Usage)
    attempts: list[Attempt] = Field(default_factory=list)


class StreamEvent(BaseModel):
    kind: Literal["text", "reasoning", "tool_call_delta", "done"]
    text: str = ""
    tool_index: int | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    arguments_delta: str | None = None
    result: ChatResult | None = None


class EmbeddingResult(BaseModel):
    vectors: list[list[float]]
    model: str
    dimension: int
    profile: str
    duration_ms: float
    usage: Usage = Field(default_factory=Usage)
    cost: float = 0  # Local CPU inference has no provider API charge.
