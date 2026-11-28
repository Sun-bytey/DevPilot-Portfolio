from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from devpilot.auth.models import User
from devpilot.auth.sessions import COOKIE_NAME, CurrentSession, find_session, require_csrf
from devpilot.db import get_session
from devpilot.errors import AppError
from devpilot.spaces.models import Role, Space, SpaceMember

SessionDep = Annotated[AsyncSession, Depends(get_session)]


def check_origin(request: Request) -> None:
    supplied = request.headers.get("origin")
    if supplied not in request.app.state.settings.origin_set:
        raise AppError("ORIGIN_INVALID", "请求来源不受信任。", status_code=403)
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site == "cross-site":
        raise AppError("ORIGIN_INVALID", "请求来源不受信任。", status_code=403)


async def current_session(request: Request, session: SessionDep) -> CurrentSession:
    async with session.begin():
        current = await find_session(session, request.cookies.get(COOKIE_NAME))
    if current is None:
        raise AppError("AUTH_REQUIRED", "请登录后继续。", status_code=401)
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        check_origin(request)
        require_csrf(current, request.headers.get("x-csrf-token"))
    return current


CurrentDep = Annotated[CurrentSession, Depends(current_session)]


@dataclass(frozen=True)
class ActorContext:
    user_id: UUID
    space_id: UUID
    role: Role
    acl_revision: int


async def resolve_actor(
    session: AsyncSession, user_id: UUID, space_id: UUID, *, lock: bool = False
) -> tuple[ActorContext, Space]:
    statement = select(Space).where(Space.id == space_id)
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    space = await session.scalar(statement)
    role = await session.scalar(
        select(SpaceMember.role)
        .join(User)
        .where(
            SpaceMember.space_id == space_id,
            SpaceMember.user_id == user_id,
            User.is_active.is_(True),
        )
    )
    if space is None or role is None:
        raise AppError("RESOURCE_NOT_FOUND", "空间不存在或你已没有访问权限。", status_code=404)
    return ActorContext(user_id, space_id, Role(role), space.acl_revision), space


async def space_actor(space_id: UUID, current: CurrentDep, session: SessionDep) -> ActorContext:
    async with session.begin():
        actor, _ = await resolve_actor(session, current.user_id, space_id)
    return actor


ActorDep = Annotated[ActorContext, Depends(space_actor)]


def idempotency_key(
    value: Annotated[
        str,
        Header(alias="Idempotency-Key", min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$"),
    ],
) -> str:
    return value


KeyDep = Annotated[str, Depends(idempotency_key)]
