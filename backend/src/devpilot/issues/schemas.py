from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from devpilot.issues.models import IssueStatus, Priority

Step = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class IssueCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=5, max_length=120)
    description: str = Field(min_length=1, max_length=10000)
    reproduction_steps: list[Step] = Field(min_length=1, max_length=20)
    acceptance_criteria: list[Step] = Field(min_length=1, max_length=20)
    priority: Priority = Priority.MEDIUM
    assignee_id: UUID | None = None


class IssueUpdate(IssueCreate):
    expected_revision: int = Field(ge=1)


class IssueTransition(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    target_status: IssueStatus
    expected_revision: int = Field(ge=1)
    reason: str | None = Field(default=None, min_length=1, max_length=1000)


class CommentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    body: str = Field(min_length=1, max_length=5000)


class IssueMetadata(BaseModel):
    origin: Literal["manual", "seed", "agent"]
    seed_key: str | None = None


class IssueSummary(BaseModel):
    id: UUID
    space_id: UUID
    issue_no: str
    title: str
    priority: Priority
    status: IssueStatus
    creator_id: UUID
    assignee_id: UUID | None
    revision: int
    created_at: datetime
    updated_at: datetime
    can_edit: bool
    observed_at: datetime


class IssueSnapshot(BaseModel):
    id: UUID
    space_id: UUID
    issue_no: str
    title: str
    description: str
    reproduction_steps: list[str]
    acceptance_criteria: list[str]
    priority: Priority
    status: IssueStatus
    creator_id: UUID
    assignee_id: UUID | None
    source_approval_id: UUID | None
    metadata: IssueMetadata
    revision: int
    created_at: datetime
    updated_at: datetime


class IssueDetail(IssueSnapshot):
    can_edit: bool
    can_comment: bool
    observed_at: datetime


class IssueList(BaseModel):
    items: list[IssueSummary]
    next_cursor: str | None = None


class RevisionSummary(BaseModel):
    revision: int
    actor_id: UUID
    actor_username: str
    action: Literal["create", "update", "transition"]
    reason: str | None
    snapshot: IssueSnapshot
    created_at: datetime


class RevisionList(BaseModel):
    items: list[RevisionSummary]
    next_cursor: int | None = None


class CommentSummary(BaseModel):
    id: UUID
    issue_id: UUID
    author_id: UUID
    author_username: str
    body: str
    created_at: datetime


class CommentList(BaseModel):
    items: list[CommentSummary]
    next_cursor: str | None = None


class AssigneeOption(BaseModel):
    user_id: UUID
    username: str


class AssigneeList(BaseModel):
    items: list[AssigneeOption]
    next_cursor: str | None = None
