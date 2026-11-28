from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from devpilot.db import Base


class IssueStatus(StrEnum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    RESOLVED = "resolved"
    CLOSED = "closed"


class Priority(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class Issue(Base):
    __tablename__ = "issues"
    __table_args__ = (
        CheckConstraint(
            "status IN ('open','in_progress','resolved','closed')", name="ck_issue_status"
        ),
        CheckConstraint("priority IN ('low','medium','high','critical')", name="ck_issue_priority"),
        CheckConstraint("revision > 0", name="ck_issue_revision"),
        CheckConstraint("char_length(title) BETWEEN 5 AND 120", name="ck_issue_title"),
        CheckConstraint(
            "char_length(description) BETWEEN 1 AND 10000", name="ck_issue_description"
        ),
        Index("ix_issues_space_created", "space_id", "created_at", "id"),
        Index("ix_issues_space_status_created", "space_id", "status", "created_at", "id"),
        Index("ix_issues_space_assignee", "space_id", "assignee_id"),
        Index(
            "uq_issues_seed_key",
            "space_id",
            text("(metadata ->> 'seed_key')"),
            unique=True,
            postgresql_where=text("metadata ->> 'origin' = 'seed'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id"))
    issue_no: Mapped[str] = mapped_column(
        String(32), unique=True, server_default=text("next_issue_no()")
    )
    title: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text)
    reproduction_steps: Mapped[list[str]] = mapped_column(JSONB)
    acceptance_criteria: Mapped[list[str]] = mapped_column(JSONB)
    priority: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="open", server_default="open")
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    assignee_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    source_approval_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("approval_requests.id", use_alter=True, name="fk_issue_approval"),
        unique=True,
        nullable=True,
    )
    details: Mapped[dict[str, Any]] = mapped_column("metadata", JSONB)
    revision: Mapped[int] = mapped_column(default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class IssueRevision(Base):
    __tablename__ = "issue_revisions"

    issue_id: Mapped[UUID] = mapped_column(ForeignKey("issues.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(String(20))
    reason: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class IssueComment(Base):
    __tablename__ = "issue_comments"
    __table_args__ = (
        CheckConstraint("char_length(body) BETWEEN 1 AND 5000", name="ck_issue_comment_body"),
        Index("ix_issue_comments_created", "issue_id", "created_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    issue_id: Mapped[UUID] = mapped_column(ForeignKey("issues.id"))
    author_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
