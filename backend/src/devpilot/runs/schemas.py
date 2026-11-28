from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from devpilot.llm.usage import Usage
from devpilot.retrieval.schemas import SearchInput


class RunCreate(SearchInput):
    query: str = Field(alias="input", min_length=1, max_length=2000)
    agent_mode: Literal["rag", "single", "multi"] = "rag"


class IssueDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str = Field(min_length=5, max_length=120)
    description: str = Field(min_length=1, max_length=4000)
    steps: list[str] = Field(min_length=1, max_length=10)
    criteria: list[str] = Field(min_length=1, max_length=10)
    priority: Literal["low", "medium", "high", "critical"] = "medium"
    evidence_ids: list[str] = Field(min_length=1, max_length=8)


class Fact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1, max_length=2000)
    evidence_ids: list[str] = Field(min_length=1, max_length=8)


class Hypothesis(Fact):
    verification: str = Field(min_length=1, max_length=2000)


class IssueReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issue_id: UUID
    issue_no: str
    approval_id: UUID


class ApprovalSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    run_id: UUID
    approval_group_id: UUID
    draft_revision: int
    corpus_revision: int
    payload: IssueDraft
    payload_hash: str
    status: str
    expires_at: datetime
    decision_at: datetime | None
    issue_id: UUID | None
    can_decide: bool = False


class ApprovalEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    payload: IssueDraft


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    payload_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    decision: Literal["approve", "reject"]


class AnalysisResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal["answered", "insufficient_evidence"]
    summary: str = Field(min_length=1, max_length=3000)
    observed_facts: list[Fact] = Field(default_factory=list, max_length=12)
    hypotheses: list[Hypothesis] = Field(default_factory=list, max_length=8)
    recommended_checks: list[str] = Field(default_factory=list, max_length=10)
    conflicts: list[Fact] = Field(default_factory=list, max_length=8)
    missing_information: list[str] = Field(default_factory=list, max_length=10)
    citations: list[str] = Field(default_factory=list, max_length=8)
    issue_draft: IssueDraft | None = None
    issue_receipt: IssueReceipt | None = None


class RunSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    space_id: UUID
    conversation_id: UUID
    status: str
    revision: int
    last_seq: int
    input: str
    config_snapshot: dict[str, Any]
    corpus_manifest: dict[str, Any]
    execution_generation: int
    attempts: int
    result: AnalysisResult | None
    error: str | None
    created_at: datetime
    finished_at: datetime | None
    source_unavailable: bool = False
    corpus_changed: bool = False
    events: list[dict[str, Any]] = Field(default_factory=list)
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    tool_observations: list[dict[str, Any]] = Field(default_factory=list)
    usage_totals: dict[str, Any] = Field(default_factory=dict)
    approval: ApprovalSummary | None = None
    active_seconds: float = 0
    events_min_seq: int = 1
    recoverable: bool = False
    recovery_count: int = 0
    can_retry: bool = False
    history_truncated: bool = False
    context_changed: bool = False


class RunList(BaseModel):
    items: list[RunSummary]
    next_cursor: str | None = None


class EvidenceDetail(BaseModel):
    id: UUID
    label: str
    source_unavailable: bool
    source: dict[str, Any] | None = None


class MeteredAttempt(BaseModel):
    number: int
    outcome: str
    status_code: int | None = None
    provider_request_id: str | None = None
    duration_ms: float = 0
    usage: Usage = Field(default_factory=Usage)
    cost_estimate: str | None = None
    unknown_reason: str | None = None


class ModelCallSummary(BaseModel):
    id: UUID
    purpose: str
    model: str
    provider: str | None
    specialist: str | None
    status: str
    prompt_version: str | None
    created_at: datetime
    duration_ms: float | None
    error_code: str | None
    usage: Usage
    price: dict[str, Any] | None
    attempts: list[MeteredAttempt]
    cost_estimate: str | None
    known_cost_subtotal: str
    unknown_reason: str | None


class CostSummary(BaseModel):
    currency: Literal["CNY"] = "CNY"
    call_count: int
    recorded_attempts: int
    unknown_calls: int
    cost_estimate: str | None
    known_cost_subtotal: str
    known_input_tokens: int
    known_output_tokens: int
    unknown_usage_attempts: int


class ToolTrace(BaseModel):
    call_id: str
    name: str
    status: str
    specialist: str | None = None
    duration_ms: float | None = None
    retries: int = 0
    replays: int = 0
    error_code: str | None = None
    arguments: dict[str, Any] | None = None
    result: dict[str, Any] | None = None


class RunTelemetry(BaseModel):
    run_id: UUID
    summary: CostSummary
    model_calls: list[ModelCallSummary]
    tools: list[ToolTrace]
    indexing: CostSummary
    visible_index_versions: int
    hidden_index_versions: int
    source_unavailable: bool


class EventSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    seq: int
    type: str
    payload: dict[str, Any]
    created_at: datetime


class EventList(BaseModel):
    items: list[EventSummary]
    last_seq: int
