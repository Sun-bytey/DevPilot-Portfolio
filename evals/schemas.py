from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class SourceLabel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: str
    filename: str
    product_version: str
    line_start: int | None = None
    line_end: int | None = None
    page_start: int | None = None
    page_end: int | None = None


class EvaluationSample(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    split: Literal["development", "heldout", "heldout-v2"]
    kind: Literal["knowledge", "task"]
    group: str
    category: str
    question: str = Field(min_length=1)
    space_fixture: str = "demoshop-s06-v1"
    product_version: str | None = "v2.1"
    relevant_sources: list[SourceLabel]
    required_facts: list[str]
    forbidden_claims: list[str]
    expected_tool_constraints: list[str]
    expected_business_outcome: str
