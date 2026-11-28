import base64
import json
from datetime import datetime
from uuid import UUID

from devpilot.errors import AppError


def encode_cursor(created_at: datetime, resource_id: UUID) -> str:
    return (
        base64.urlsafe_b64encode(json.dumps([created_at.isoformat(), str(resource_id)]).encode())
        .decode()
        .rstrip("=")
    )


def decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        if len(cursor) > 256:
            raise ValueError
        created, resource = json.loads(
            base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        )
        timestamp = datetime.fromisoformat(created)
        if timestamp.tzinfo is None:
            raise ValueError
        return timestamp, UUID(resource)
    except (ValueError, TypeError, json.JSONDecodeError):
        raise AppError(
            "INVALID_CURSOR", "分页标识无效，请重新加载列表。", status_code=400
        ) from None
