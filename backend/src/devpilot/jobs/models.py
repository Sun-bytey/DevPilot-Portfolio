from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from devpilot.db import Base

TERMINAL = {"succeeded", "failed", "cancelled"}


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("kind", "resource_id", name="uq_job_resource"),
        CheckConstraint(
            "status IN ('pending','dispatched','running','waiting',"
            "'succeeded','failed','cancelled')",
            name="ck_job_status",
        ),
        CheckConstraint(
            "dispatch_generation > 0 AND execution_generation >= 0 "
            "AND attempts >= 0 AND recoveries >= 0",
            name="ck_job_generations",
        ),
        CheckConstraint(
            "completed_chunks >= 0 AND total_chunks >= completed_chunks", name="ck_job_progress"
        ),
        Index("ix_jobs_schedule", "status", "next_attempt_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id"))
    kind: Mapped[str] = mapped_column(
        String(40), default="document_index", server_default="document_index"
    )
    resource_id: Mapped[UUID] = mapped_column()
    dispatch_generation: Mapped[int] = mapped_column(default=1, server_default="1")
    execution_generation: Mapped[int] = mapped_column(default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    recoveries: Mapped[int] = mapped_column(default=0, server_default="0")
    total_chunks: Mapped[int] = mapped_column(default=0, server_default="0")
    completed_chunks: Mapped[int] = mapped_column(default=0, server_default="0")
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    worker_identity: Mapped[str | None] = mapped_column(String(200), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class JobOutbox(Base):
    __tablename__ = "job_outbox"
    __table_args__ = (
        UniqueConstraint("job_id", "generation", name="uq_outbox_generation"),
        Index("ix_outbox_schedule", "published_at", "available_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id"))
    generation: Mapped[int] = mapped_column()
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
