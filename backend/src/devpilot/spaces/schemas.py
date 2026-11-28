from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from devpilot.spaces.models import Role

AssignableRole = Literal["maintainer", "member", "viewer"]


class SpaceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=100)


class ExpectedRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)


class SpaceUpdate(ExpectedRevision):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=100)
    default_product_version: str | None = Field(default=None, min_length=1, max_length=100)


class OwnerTransfer(ExpectedRevision):
    target_user_id: UUID


class SpaceSummary(BaseModel):
    id: UUID
    name: str
    owner_id: UUID
    role: Role
    revision: int
    acl_revision: int
    default_product_version: str | None
    archived_at: datetime | None
    created_at: datetime


class SpaceList(BaseModel):
    items: list[SpaceSummary]
    next_cursor: str | None = None


class MemberCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    username: str = Field(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")
    role: AssignableRole = "member"


class MemberUpdate(ExpectedRevision):
    role: AssignableRole


class MemberSummary(BaseModel):
    user_id: UUID
    username: str
    role: Role
    revision: int
    is_active: bool
    created_at: datetime


class MemberList(BaseModel):
    items: list[MemberSummary]
    next_cursor: str | None = None
