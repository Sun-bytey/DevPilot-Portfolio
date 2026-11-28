from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from devpilot.audit.service import record
from devpilot.auth.dependencies import ActorContext, resolve_actor
from devpilot.auth.models import User
from devpilot.errors import AppError
from devpilot.idempotency import begin_action, finish_action
from devpilot.pagination import decode_cursor as _decode_cursor
from devpilot.pagination import encode_cursor as _encode_cursor
from devpilot.spaces.models import Role, Space, SpaceMember
from devpilot.spaces.schemas import (
    ExpectedRevision,
    MemberCreate,
    MemberList,
    MemberSummary,
    MemberUpdate,
    OwnerTransfer,
    SpaceCreate,
    SpaceList,
    SpaceSummary,
    SpaceUpdate,
)


def _summary(space: Space, role: Role) -> SpaceSummary:
    return SpaceSummary(
        id=space.id,
        name=space.name,
        owner_id=space.owner_id,
        role=role,
        revision=space.revision,
        acl_revision=space.acl_revision,
        default_product_version=space.default_product_version,
        archived_at=space.archived_at,
        created_at=space.created_at,
    )


def _member(member: SpaceMember, user: User) -> MemberSummary:
    return MemberSummary(
        user_id=user.id,
        username=user.username,
        role=Role(member.role),
        revision=member.revision,
        is_active=user.is_active,
        created_at=member.created_at,
    )


def _require_manager(actor: ActorContext, *, owner_only: bool = False) -> None:
    allowed = {Role.OWNER} if owner_only else {Role.OWNER, Role.MAINTAINER}
    if actor.role not in allowed:
        raise AppError("PERMISSION_DENIED", "你没有执行此操作的权限。", status_code=403)


def _writable(space: Space) -> None:
    if space.archived_at is not None:
        raise AppError("SPACE_ARCHIVED", "空间已归档，只能查看现有内容。", status_code=409)


def _revision(current: int, expected: int) -> None:
    if current != expected:
        raise AppError(
            "REVISION_CONFLICT",
            "内容已更新，请刷新后重试。",
            status_code=409,
            details={"current_revision": current},
        )


async def list_spaces(
    session: AsyncSession, user_id: UUID, *, limit: int, cursor: str | None
) -> SpaceList:
    async with session.begin():
        statement = (
            select(Space, SpaceMember.role).join(SpaceMember).where(SpaceMember.user_id == user_id)
        )
        if cursor:
            statement = statement.where(tuple_(Space.created_at, Space.id) > _decode_cursor(cursor))
        rows = (
            await session.execute(statement.order_by(Space.created_at, Space.id).limit(limit + 1))
        ).all()
        return SpaceList(
            items=[_summary(space, Role(role)) for space, role in rows[:limit]],
            next_cursor=_encode_cursor(rows[limit - 1][0].created_at, rows[limit - 1][0].id)
            if len(rows) > limit
            else None,
        )


async def get_space(session: AsyncSession, actor: ActorContext) -> SpaceSummary:
    async with session.begin():
        current, space = await resolve_actor(session, actor.user_id, actor.space_id)
        return _summary(space, current.role)


async def create_space(
    session: AsyncSession, user_id: UUID, data: SpaceCreate, key: str
) -> SpaceSummary:
    scope = "space.create"
    async with session.begin():
        request_hash, stored = await begin_action(session, user_id, scope, key, data.model_dump())
        if stored:
            await resolve_actor(session, user_id, stored.resource_id)
            return SpaceSummary.model_validate(stored.response_body)
        active = await session.scalar(select(User.is_active).where(User.id == user_id))
        if not active:
            raise AppError("AUTH_REQUIRED", "账号已停用，请联系管理员。", status_code=401)
        space = Space(id=uuid4(), name=data.name, owner_id=user_id)
        session.add(space)
        await session.flush()
        session.add(SpaceMember(space_id=space.id, user_id=user_id, role="owner"))
        result = _summary(space, Role.OWNER)
        finish_action(
            session,
            user_id,
            scope,
            key,
            request_hash,
            space.id,
            result.model_dump(mode="json"),
            201,
        )
        record(
            session,
            actor_id=user_id,
            space_id=space.id,
            action="space.create",
            resource_type="space",
            resource_id=space.id,
            details={"name": space.name},
        )
        return result


async def update_space(
    session: AsyncSession, actor: ActorContext, data: SpaceUpdate
) -> SpaceSummary:
    async with session.begin():
        current, space = await resolve_actor(session, actor.user_id, actor.space_id, lock=True)
        _require_manager(current)
        _writable(space)
        _revision(space.revision, data.expected_revision)
        space.name = data.name
        space.default_product_version = data.default_product_version
        space.revision += 1
        record(
            session,
            actor_id=actor.user_id,
            space_id=space.id,
            action="space.update",
            resource_type="space",
            resource_id=space.id,
            details={"revision": space.revision},
        )
        return _summary(space, current.role)


async def list_members(
    session: AsyncSession, actor: ActorContext, *, limit: int, cursor: str | None
) -> MemberList:
    async with session.begin():
        current, _ = await resolve_actor(session, actor.user_id, actor.space_id)
        _require_manager(current)
        statement = (
            select(SpaceMember, User).join(User).where(SpaceMember.space_id == actor.space_id)
        )
        if cursor:
            statement = statement.where(
                tuple_(SpaceMember.created_at, SpaceMember.user_id) > _decode_cursor(cursor)
            )
        rows = (
            await session.execute(
                statement.order_by(SpaceMember.created_at, SpaceMember.user_id).limit(limit + 1)
            )
        ).all()
        return MemberList(
            items=[_member(member, user) for member, user in rows[:limit]],
            next_cursor=_encode_cursor(rows[limit - 1][0].created_at, rows[limit - 1][0].user_id)
            if len(rows) > limit
            else None,
        )


async def add_member(
    session: AsyncSession, actor: ActorContext, data: MemberCreate, key: str
) -> MemberSummary:
    scope = f"space.{actor.space_id}.member.create"
    async with session.begin():
        request_hash, stored = await begin_action(
            session, actor.user_id, scope, key, data.model_dump()
        )
        current, space = await resolve_actor(session, actor.user_id, actor.space_id, lock=True)
        _require_manager(current)
        if stored:
            return MemberSummary.model_validate(stored.response_body)
        _writable(space)
        user = await session.scalar(
            select(User).where(User.username == data.username.lower(), User.is_active.is_(True))
        )
        if user is None:
            raise AppError(
                "RESOURCE_NOT_FOUND", "找不到可添加的账号，请先由管理员创建账号。", status_code=404
            )
        if await session.get(SpaceMember, (space.id, user.id)):
            raise AppError("MEMBER_EXISTS", "该账号已是空间成员。", status_code=409)
        member = SpaceMember(space_id=space.id, user_id=user.id, role=data.role)
        session.add(member)
        space.acl_revision += 1
        space.revision += 1
        await session.flush()
        result = _member(member, user)
        finish_action(
            session,
            actor.user_id,
            scope,
            key,
            request_hash,
            user.id,
            result.model_dump(mode="json"),
            201,
        )
        record(
            session,
            actor_id=actor.user_id,
            space_id=space.id,
            action="member.add",
            resource_type="user",
            resource_id=user.id,
            details={"role": data.role},
        )
        return result


async def change_member(
    session: AsyncSession,
    actor: ActorContext,
    user_id: UUID,
    data: MemberUpdate | ExpectedRevision,
    *,
    remove: bool = False,
) -> MemberSummary | None:
    async with session.begin():
        current, space = await resolve_actor(session, actor.user_id, actor.space_id, lock=True)
        _require_manager(current)
        _writable(space)
        member = await session.get(SpaceMember, (space.id, user_id))
        if member is None:
            raise AppError("RESOURCE_NOT_FOUND", "成员不存在。", status_code=404)
        if member.role == "owner":
            raise AppError(
                "OWNER_PROTECTED", "请使用转移所有权操作变更空间所有者。", status_code=409
            )
        _revision(member.revision, data.expected_revision)
        space.acl_revision += 1
        space.revision += 1
        if remove:
            await session.delete(member)
            result = None
        else:
            assert isinstance(data, MemberUpdate)
            member.role = data.role
            member.revision += 1
            user = await session.get(User, user_id)
            assert user is not None
            result = _member(member, user)
        record(
            session,
            actor_id=actor.user_id,
            space_id=space.id,
            action="member.remove" if remove else "member.update",
            resource_type="user",
            resource_id=user_id,
            details={} if remove else {"role": member.role},
        )
        return result


async def archive_space(
    session: AsyncSession, actor: ActorContext, data: ExpectedRevision, key: str
) -> SpaceSummary:
    scope = f"space.{actor.space_id}.archive"
    async with session.begin():
        request_hash, stored = await begin_action(
            session, actor.user_id, scope, key, data.model_dump()
        )
        current, space = await resolve_actor(session, actor.user_id, actor.space_id, lock=True)
        if stored:
            return SpaceSummary.model_validate(stored.response_body)
        _require_manager(current, owner_only=True)
        _writable(space)
        _revision(space.revision, data.expected_revision)
        from devpilot.runs.models import NONTERMINAL, Run

        if await session.scalar(
            select(Run.id).where(Run.space_id == space.id, Run.status.in_(NONTERMINAL)).limit(1)
        ):
            raise AppError(
                "SPACE_HAS_ACTIVE_RUNS", "仍有未结束任务，暂不能归档空间。", status_code=409
            )
        space.archived_at = datetime.now(UTC)
        space.revision += 1
        result = _summary(space, current.role)
        finish_action(
            session,
            actor.user_id,
            scope,
            key,
            request_hash,
            space.id,
            result.model_dump(mode="json"),
            200,
        )
        record(
            session,
            actor_id=actor.user_id,
            space_id=space.id,
            action="space.archive",
            resource_type="space",
            resource_id=space.id,
        )
        return result


async def transfer_owner(
    session: AsyncSession, actor: ActorContext, data: OwnerTransfer, key: str
) -> SpaceSummary:
    scope = f"space.{actor.space_id}.transfer-owner"
    async with session.begin():
        request_hash, stored = await begin_action(
            session, actor.user_id, scope, key, data.model_dump(mode="json")
        )
        current, space = await resolve_actor(session, actor.user_id, actor.space_id, lock=True)
        if stored:
            return SpaceSummary.model_validate(stored.response_body)
        _require_manager(current, owner_only=True)
        _writable(space)
        _revision(space.revision, data.expected_revision)
        target = await session.get(SpaceMember, (space.id, data.target_user_id))
        user = await session.get(User, data.target_user_id)
        if target is None or user is None or not user.is_active:
            raise AppError("RESOURCE_NOT_FOUND", "目标必须是当前空间的有效成员。", status_code=404)
        if data.target_user_id == actor.user_id:
            raise AppError("INVALID_OWNER_TRANSFER", "请选择其他有效成员。", status_code=400)
        owner = await session.get(SpaceMember, (space.id, actor.user_id))
        assert owner is not None
        owner.role, owner.revision = "maintainer", owner.revision + 1
        await session.flush()
        target.role, target.revision = "owner", target.revision + 1
        space.owner_id = data.target_user_id
        space.acl_revision += 1
        space.revision += 1
        result = _summary(space, Role.MAINTAINER)
        finish_action(
            session,
            actor.user_id,
            scope,
            key,
            request_hash,
            space.id,
            result.model_dump(mode="json"),
            200,
        )
        record(
            session,
            actor_id=actor.user_id,
            space_id=space.id,
            action="space.transfer_owner",
            resource_type="space",
            resource_id=space.id,
            details={"new_owner_id": str(user.id)},
        )
        return result
