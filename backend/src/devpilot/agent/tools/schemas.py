from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from devpilot.issues.models import IssueStatus
from devpilot.runs.schemas import IssueDraft


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SearchKnowledge(Arguments):
    query: str = Field(min_length=1, max_length=1000)
    product_version: str | None = None
    top_k: int = Field(default=4, ge=1, le=8)


class ReadExcerpt(Arguments):
    evidence_id: str | None = Field(default=None, pattern=r"^E[1-8]$")
    version_id: UUID | None = None
    locator: dict[str, Any] | None = None

    @model_validator(mode="after")
    def one_source(self) -> "ReadExcerpt":
        if bool(self.evidence_id) == bool(self.version_id and self.locator):
            raise ValueError("Use evidence_id or version_id with locator")
        if self.evidence_id and (self.version_id or self.locator):
            raise ValueError("Do not mix source selectors")
        return self


class SearchIssues(Arguments):
    query: str = Field(min_length=1, max_length=200)
    status: IssueStatus | None = None
    limit: int = Field(default=5, ge=1, le=10)


class GetIssue(Arguments):
    issue_id: UUID


class ProposeIssue(IssueDraft):
    pass


class ToolError(BaseModel):
    code: str
    message: str
    retryable: bool = False


class ToolResult(BaseModel):
    ok: bool
    data: dict[str, Any] = Field(default_factory=dict)
    error: ToolError | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    truncated: bool = False
