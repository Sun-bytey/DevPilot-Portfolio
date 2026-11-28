from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field, model_validator

from devpilot.runs.schemas import AnalysisResult, Fact, Hypothesis, IssueDraft


class AgentAnalysis(AnalysisResult):
    issue_draft: None = None
    issue_receipt: None = None


class PlanIntent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    task_type: Literal["qa", "analysis", "draft_issue"]
    normalized_question: str = Field(min_length=1, max_length=2000)
    product_version: str | None


class IntentPlan(PlanIntent):
    missing_required_fields: list[str] = Field(default_factory=list, max_length=6)
    plan: list[str] = Field(min_length=1, max_length=6)


class PlanningGap(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal[
        "missing_subject",
        "missing_behavior",
        "missing_scope",
        "searchable_evidence",
        "execution_setup",
        "execution_observation",
        "verification_detail",
    ]
    detail: str = Field(min_length=1, max_length=240)


class MultiIntentPlan(PlanIntent):
    gaps: list[PlanningGap] = Field(max_length=6)
    plan: list[str] = Field(min_length=1, max_length=6)
    research_targets: list[Annotated[str, Field(min_length=1, max_length=240)]] = Field(
        max_length=6, description="可用当前空间只读检索或核对的问题。没有则返回空数组。"
    )


class SpecialistTask(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    role: Literal["research", "analysis"]
    task: str = Field(min_length=1, max_length=1000)
    depends_on: list[Literal["research", "analysis"]] = Field(default_factory=list, max_length=1)


class DelegationPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tasks: list[SpecialistTask] = Field(default_factory=list, max_length=2)

    @model_validator(mode="after")
    def dependencies(self) -> "DelegationPlan":
        roles = [task.role for task in self.tasks]
        if len(set(roles)) != len(roles):
            raise ValueError("Each specialist can be delegated only once")
        for task in self.tasks:
            if task.role in task.depends_on or not set(task.depends_on) <= set(roles):
                raise ValueError("Invalid specialist dependency")
        if self.tasks and all(task.depends_on for task in self.tasks):
            raise ValueError("Cyclic specialist dependencies")
        return self


class ResearchResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    evidence_ids: list[str] = Field(default_factory=list, max_length=8)
    facts: list[Fact] = Field(default_factory=list, max_length=3)
    gaps: list[str] = Field(default_factory=list, max_length=4)


class SpecialistAnalysis(ResearchResult):
    hypotheses: list[Hypothesis] = Field(default_factory=list, max_length=2)
    contradictions: list[Fact] = Field(default_factory=list, max_length=2)
    checks: list[str] = Field(default_factory=list, max_length=4)


class DraftPreparation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal["ready", "needs_information"]
    summary: str = Field(min_length=1, max_length=3000)
    candidate: IssueDraft | None
    missing_required_fields: list[str] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def readiness(self) -> "DraftPreparation":
        if self.status == "ready":
            if self.candidate is None or self.missing_required_fields:
                raise ValueError(
                    "A ready draft requires a complete candidate and no blocking fields"
                )
        elif self.candidate is not None or not self.missing_required_fields:
            raise ValueError(
                "An incomplete draft must identify missing fields and have no candidate"
            )
        return self


class GraphState(TypedDict):
    run_id: str
    question: str
    plan: dict[str, Any]
    messages: list[dict[str, Any]]
    pending_tools: list[dict[str, Any]]
    observations: list[dict[str, Any]]
    analysis_result: dict[str, Any] | None
    repair_count: int
    step_count: int
    warnings: list[str]
    approval_group_id: str | None
    agent_mode: NotRequired[str]
    delegation: NotRequired[dict[str, Any]]
    specialists: NotRequired[dict[str, Any]]
    merge_schema_feedback: NotRequired[dict[str, Any]]
