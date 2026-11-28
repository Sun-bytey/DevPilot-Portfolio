import asyncio
import secrets
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from typing import cast

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from devpilot.audit.service import record
from devpilot.auth.models import AuthSession, User
from devpilot.auth.passwords import hash_password, hasher, verify_password
from devpilot.auth.schemas import LoginInput, LoginResponse, UserSummary
from devpilot.auth.sessions import csrf_token, digest
from devpilot.config import Settings
from devpilot.errors import AppError

_LIMIT_SCRIPT = """
local a = redis.call('INCR', KEYS[1])
if a == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
local b = redis.call('INCR', KEYS[2])
if b == 1 then redis.call('EXPIRE', KEYS[2], ARGV[1]) end
return {a, b, math.max(redis.call('TTL', KEYS[1]), redis.call('TTL', KEYS[2]))}
"""


async def login(
    session: AsyncSession,
    redis: Redis,
    settings: Settings,
    data: LoginInput,
    ip: str,
    hash_slots: asyncio.Semaphore,
    old_cookie: str | None,
) -> tuple[LoginResponse, str]:
    prefix = settings.auth_rate_prefix
    try:
        counts = await cast(
            Awaitable[list[int]],
            redis.eval(
                _LIMIT_SCRIPT,
                2,
                f"{prefix}:account:{digest(data.username)}",
                f"{prefix}:ip:{digest(ip)}",
                str(settings.login_window_seconds),
            ),
        )
    except RedisError:
        raise AppError(
            "QUEUE_UNAVAILABLE", "登录服务暂不可用，请稍后重试。", status_code=503, retryable=True
        ) from None
    if counts[0] > settings.login_account_limit or counts[1] > settings.login_ip_limit:
        raise AppError(
            "RATE_LIMITED",
            "登录尝试过于频繁，请稍后重试。",
            status_code=429,
            retryable=True,
            details={"retry_after": max(1, counts[2])},
        )
    async with session.begin():
        user = await session.scalar(select(User).where(User.username == data.username))
        password_hash = user.password_hash if user is not None else None
    async with hash_slots:
        valid = await asyncio.to_thread(
            verify_password, password_hash, data.password.get_secret_value()
        )
        updated_hash = None
        if valid and password_hash and hasher.check_needs_rehash(password_hash):
            updated_hash = await asyncio.to_thread(hash_password, data.password.get_secret_value())
    if not valid or user is None:
        raise AppError("INVALID_CREDENTIALS", "用户名或密码不正确。", status_code=401)
    raw = secrets.token_urlsafe(32)
    csrf = csrf_token(raw)
    async with session.begin():
        current = await session.scalar(
            select(User)
            .where(User.id == user.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if current is None or not current.is_active or current.password_hash != password_hash:
            raise AppError("INVALID_CREDENTIALS", "用户名或密码不正确。", status_code=401)
        if updated_hash is not None:
            current.password_hash = updated_hash
        if old_cookie:
            await session.execute(
                delete(AuthSession).where(AuthSession.token_hash == digest(old_cookie))
            )
        session.add(
            AuthSession(
                token_hash=digest(raw),
                user_id=current.id,
                csrf_hash=digest(csrf),
                expires_at=datetime.now(UTC) + timedelta(seconds=settings.session_ttl_seconds),
            )
        )
        record(
            session,
            actor_id=current.id,
            space_id=None,
            action="auth.login",
            resource_type="user",
            resource_id=current.id,
        )
    return LoginResponse(user=UserSummary(id=user.id, username=user.username), csrf_token=csrf), raw
