from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from devpilot.audit.models import AuditLog


def record(
    session: AsyncSession,
    *,
    actor_id: UUID | None,
    space_id: UUID | None,
    action: str,
    resource_type: str,
    resource_id: UUID,
    details: dict[str, Any] | None = None,
) -> None:
    session.add(
        AuditLog(
            actor_id=actor_id,
            space_id=space_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            details=details or {},
        )
    )
