from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from devpilot.db import Base

NONTERMINAL = {"queued", "running", "waiting_approval", "cancelling"}


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "conversation_id", "owner_id"],
            ["conversations.space_id", "conversations.id", "conversations.owner_id"],
        ),
        UniqueConstraint("id", "conversation_id"),
        CheckConstraint(
            "active_seconds >= 0 AND events_min_seq >= 1 AND events_min_seq <= last_seq + 1",
            name="ck_run_recovery_counters",
        ),
        CheckConstraint(
            "status IN ('queued','running','waiting_approval','cancelling',"
            "'succeeded','failed','cancelled')",
            name="ck_run_status",
        ),
        CheckConstraint(
            "revision > 0 AND last_seq >= 0 AND execution_generation >= 0 AND attempts >= 0",
            name="ck_run_counters",
        ),
        Index(
            "uq_conversation_active_run",
            "conversation_id",
            unique=True,
            postgresql_where=text("status IN ('queued','running','waiting_approval','cancelling')"),
        ),
        Index("ix_runs_owner_space_created", "owner_id", "space_id", "created_at", "id"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id"))
    owner_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    conversation_id: Mapped[UUID] = mapped_column()
    status: Mapped[str] = mapped_column(String(30), default="queued", server_default="queued")
    revision: Mapped[int] = mapped_column(default=1, server_default="1")
    last_seq: Mapped[int] = mapped_column(default=0, server_default="0")
    input: Mapped[str] = mapped_column(Text)
    input_hash: Mapped[str] = mapped_column(String(64))
    config_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    corpus_manifest: Mapped[dict[str, Any]] = mapped_column(JSONB)
    graph_thread_id: Mapped[UUID] = mapped_column(unique=True)
    execution_generation: Mapped[int] = mapped_column(default=0, server_default="0")
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    usage_totals: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    active_seconds: Mapped[float] = mapped_column(Float, default=0, server_default="0")
    events_min_seq: Mapped[int] = mapped_column(default=1, server_default="1")
    recoverable: Mapped[bool] = mapped_column(default=False, server_default="false")
    context_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default="{}"
    )
    memory_proposal_attempted: Mapped[bool] = mapped_column(default=False, server_default="false")


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        ForeignKeyConstraint(["run_id", "conversation_id"], ["runs.id", "runs.conversation_id"]),
        UniqueConstraint("run_id", "role"),
        CheckConstraint("role IN ('user','assistant')", name="ck_message_role"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id"), index=True)
    run_id: Mapped[UUID] = mapped_column()
    role: Mapped[str] = mapped_column(String(20))
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RunEvent(Base):
    __tablename__ = "run_events"
    __table_args__ = (UniqueConstraint("run_id", "event_key"),)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("runs.id"), primary_key=True)
    seq: Mapped[int] = mapped_column(primary_key=True)
    type: Mapped[str] = mapped_column(String(80))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    event_key: Mapped[str] = mapped_column(String(150))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Evidence(Base):
    __tablename__ = "evidence"
    __table_args__ = (
        UniqueConstraint("run_id", "label"),
        CheckConstraint(
            "(kind = 'document' AND source_id IS NOT NULL AND version_id IS NOT NULL "
            "AND issue_id IS NULL) OR (kind = 'issue' AND source_id IS NULL "
            "AND version_id IS NULL AND issue_id IS NOT NULL)",
            name="ck_evidence_source_kind",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("runs.id"), index=True)
    label: Mapped[str] = mapped_column(String(10))
    kind: Mapped[str] = mapped_column(String(30), default="document")
    source_id: Mapped[UUID | None] = mapped_column(ForeignKey("chunks.id"), nullable=True)
    version_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("document_versions.id"), nullable=True
    )
    issue_id: Mapped[UUID | None] = mapped_column(ForeignKey("issues.id"), nullable=True)
    source_revision: Mapped[int] = mapped_column()
    locator: Mapped[dict[str, Any]] = mapped_column(JSONB)
    excerpt: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64))
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ToolObservation(Base):
    __tablename__ = "tool_observations"
    __table_args__ = (UniqueConstraint("run_id", "call_id"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("runs.id"), index=True)
    call_id: Mapped[str] = mapped_column(String(200))
    name: Mapped[str] = mapped_column(String(64))
    arguments: Mapped[dict[str, Any]] = mapped_column(JSONB)
    result: Mapped[dict[str, Any]] = mapped_column(JSONB)
    execution_generation: Mapped[int] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ApprovalRequest(Base):
    __tablename__ = "approval_requests"
    __table_args__ = (
        UniqueConstraint("approval_group_id", "draft_revision"),
        CheckConstraint("draft_revision > 0", name="ck_approval_revision"),
        CheckConstraint(
            "status IN ('preparing','pending','approved','rejected',"
            "'expired','superseded','executed')",
            name="ck_approval_status",
        ),
        Index(
            "uq_approval_current",
            "run_id",
            unique=True,
            postgresql_where=text("status IN ('preparing','pending','approved')"),
        ),
        Index("ix_approval_expiry", "status", "expires_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("runs.id"), index=True)
    approval_group_id: Mapped[UUID] = mapped_column()
    draft_revision: Mapped[int] = mapped_column()
    corpus_revision: Mapped[int] = mapped_column()
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    payload_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20))
    approved_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decision_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    issue_id: Mapped[UUID | None] = mapped_column(ForeignKey("issues.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
