import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from devpilot.auth.models import AuthSession, User
from devpilot.errors import AppError

COOKIE_NAME = "devpilot_session"


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def csrf_token(raw_session: str) -> str:
    return digest("devpilot-csrf-v1:" + raw_session)


@dataclass(frozen=True)
class CurrentSession:
    user_id: UUID
    username: str
    token_hash: str
    csrf_hash: str
    csrf_token: str


async def find_session(session: AsyncSession, raw: str | None) -> CurrentSession | None:
    if not raw or len(raw) > 128:
        return None
    row = (
        await session.execute(
            select(AuthSession, User)
            .join(User)
            .where(
                AuthSession.token_hash == digest(raw),
                AuthSession.expires_at > datetime.now(UTC),
                User.is_active.is_(True),
            )
        )
    ).one_or_none()
    if row is None:
        return None
    stored, user = row
    return CurrentSession(
        user.id, user.username, stored.token_hash, stored.csrf_hash, csrf_token(raw)
    )


def require_csrf(current: CurrentSession, supplied: str | None) -> None:
    if (
        not supplied
        or len(supplied) > 128
        or not secrets.compare_digest(digest(supplied), current.csrf_hash)
    ):
        raise AppError("CSRF_INVALID", "安全校验失败，请刷新页面后重试。", status_code=403)
