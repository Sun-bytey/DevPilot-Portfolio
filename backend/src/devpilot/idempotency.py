import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from devpilot.db import Base
from devpilot.errors import AppError


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"
    __table_args__ = (UniqueConstraint("user_id", "scope", "key", name="uq_idempotency_scope_key"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    scope: Mapped[str] = mapped_column(String(200))
    key: Mapped[str] = mapped_column(String(100))
    request_hash: Mapped[str] = mapped_column(String(64))
    resource_id: Mapped[UUID] = mapped_column()
    response_code: Mapped[int] = mapped_column()
    response_body: Mapped[dict[str, Any]] = mapped_column(JSONB)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


async def begin_action(
    session: AsyncSession, user_id: UUID, scope: str, key: str, payload: dict[str, Any]
) -> tuple[str, IdempotencyRecord | None]:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    request_hash = hashlib.sha256(encoded.encode()).hexdigest()
    lock = int.from_bytes(
        hashlib.sha256(f"{user_id}:{scope}:{key}".encode()).digest()[:8], signed=True
    )
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock})
    stored = await session.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.user_id == user_id,
            IdempotencyRecord.scope == scope,
            IdempotencyRecord.key == key,
        )
    )
    if stored is not None and stored.expires_at <= datetime.now(UTC):
        await session.delete(stored)
        await session.flush()
        stored = None
    if stored is not None and stored.request_hash != request_hash:
        raise AppError(
            "IDEMPOTENCY_CONFLICT", "相同操作标识对应了不同内容，请重新发起操作。", status_code=409
        )
    return request_hash, stored


def finish_action(
    session: AsyncSession,
    user_id: UUID,
    scope: str,
    key: str,
    request_hash: str,
    resource_id: UUID,
    body: dict[str, Any],
    status: int,
) -> None:
    session.add(
        IdempotencyRecord(
            user_id=user_id,
            scope=scope,
            key=key,
            request_hash=request_hash,
            resource_id=resource_id,
            response_code=status,
            response_body=body,
            expires_at=datetime.now(UTC) + timedelta(days=7),
        )
    )
