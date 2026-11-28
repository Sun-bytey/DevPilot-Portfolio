from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import DateTime, Float, ForeignKey, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from devpilot.db import Base


class ModelCall(Base):
    __tablename__ = "model_calls"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    job_id: Mapped[UUID | None] = mapped_column(ForeignKey("jobs.id"), index=True, nullable=True)
    run_id: Mapped[UUID | None] = mapped_column(ForeignKey("runs.id"), index=True, nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(100), nullable=True)
    attempts: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB, nullable=True)
    metering: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    purpose: Mapped[str] = mapped_column(String(40), default="document_embedding")
    model: Mapped[str] = mapped_column(String(200))
    embedding_profile: Mapped[str] = mapped_column(String(200))
    request_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20))
    usage: Mapped[dict[str, Any]] = mapped_column(JSONB)
    duration_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    cost_estimate: Mapped[float | None] = mapped_column(Float, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
