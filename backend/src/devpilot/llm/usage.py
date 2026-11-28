from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Usage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    cached_input_tokens: int | None = Field(default=None, ge=0)
    reasoning_tokens: int | None = Field(default=None, ge=0)


class Attempt(BaseModel):
    number: int
    status_code: int | None = None
    provider_request_id: str | None = None
    outcome: Literal[
        "pending",
        "success",
        "http_error",
        "transport_error",
        "schema_error",
        "stream_error",
        "cancelled",
    ] = "pending"
    duration_ms: float = 0
    usage: Usage = Field(default_factory=Usage)
    # Missing prices or provider usage never mean a zero-cost request.
    cost: float | None = None
