import hashlib
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from devpilot.audit.service import record
from devpilot.auth.dependencies import ActorContext, resolve_actor
from devpilot.conversations.models import Conversation
from devpilot.errors import AppError
from devpilot.idempotency import begin_action, finish_action
from devpilot.memory.models import Memory
from devpilot.memory.schemas import MemoryCreate, MemoryList, MemorySummary, MemoryUpdate
from devpilot.pagination import decode_cursor, encode_cursor
from devpilot.spaces.models import SpaceMember


async def revision(session: AsyncSession, actor: ActorContext) -> int:
    value = await session.scalar(
        select(SpaceMember.memory_revision).where(
            SpaceMember.space_id == actor.space_id, SpaceMember.user_id == actor.user_id
        )
    )
    if value is None:
        raise AppError("RESOURCE_NOT_FOUND", "空间不存在或你已没有访问权限。", status_code=404)
    return value


async def invalidate(session: AsyncSession, actor: ActorContext) -> None:
    await session.execute(
        update(SpaceMember)
        .where(SpaceMember.space_id == actor.space_id, SpaceMember.user_id == actor.user_id)
        .values(memory_revision=SpaceMember.memory_revision + 1)
    )
    await session.execute(
        update(Conversation)
        .where(Conversation.space_id == actor.space_id, Conversation.owner_id == actor.user_id)
        .values(summary=None, summary_through_message_id=None, summary_source_manifest={})
    )


async def list_memories(
    session: AsyncSession, actor: ActorContext, limit: int, cursor: str | None
) -> MemoryList:
    async with session.begin():
        await resolve_actor(session, actor.user_id, actor.space_id)
        statement = select(Memory).where(
            Memory.user_id == actor.user_id,
            Memory.space_id == actor.space_id,
            Memory.status != "deleted",
        )
        if cursor:
            statement = statement.where(
                tuple_(Memory.created_at, Memory.id) < decode_cursor(cursor)
            )
        rows = list(
            await session.scalars(
                statement.order_by(Memory.created_at.desc(), Memory.id.desc()).limit(limit + 1)
            )
        )
        return MemoryList(
            items=[MemorySummary.model_validate(row) for row in rows[:limit]],
            memory_revision=await revision(session, actor),
            next_cursor=encode_cursor(rows[limit - 1].created_at, rows[limit - 1].id)
            if len(rows) > limit
            else None,
        )


async def create(
    session: AsyncSession, actor: ActorContext, data: MemoryCreate, key: str
) -> MemorySummary:
    async with session.begin():
        _, space = await resolve_actor(session, actor.user_id, actor.space_id, lock=True)
        if space.archived_at:
            raise AppError("SPACE_ARCHIVED", "归档空间不能新增记忆。", status_code=409)
        scope = f"space.{actor.space_id}.memory.create"
        digest, stored = await begin_action(session, actor.user_id, scope, key, data.model_dump())
        if stored:
            item = await session.get(Memory, stored.resource_id)
            if item is None or item.status == "deleted":
                raise AppError("RESOURCE_NOT_FOUND", "记忆已删除。", status_code=404)
            return MemorySummary.model_validate(item)
        item = Memory(
            space_id=actor.space_id,
            user_id=actor.user_id,
            kind=data.kind,
            content=data.content,
            content_hash=hashlib.sha256(data.content.encode()).hexdigest(),
            status="confirmed",
            confirmed_at=datetime.now(UTC),
        )
        session.add(item)
        await session.flush()
        await invalidate(session, actor)
        record(
            session,
            actor_id=actor.user_id,
            space_id=actor.space_id,
            action="memory.create",
            resource_type="memory",
            resource_id=item.id,
        )
        result = MemorySummary.model_validate(item)
        finish_action(
            session, actor.user_id, scope, key, digest, item.id, result.model_dump(mode="json"), 201
        )
        return result


async def change(
    session: AsyncSession,
    actor: ActorContext,
    mid: UUID,
    expected_revision: int,
    action: Literal["edit", "confirm", "delete"],
    data: MemoryUpdate | None = None,
) -> MemorySummary:
    async with session.begin():
        _, space = await resolve_actor(session, actor.user_id, actor.space_id, lock=True)
        if space.archived_at:
            raise AppError("SPACE_ARCHIVED", "归档空间不能修改记忆。", status_code=409)
        item = await session.scalar(
            select(Memory)
            .where(
                Memory.id == mid, Memory.space_id == actor.space_id, Memory.user_id == actor.user_id
            )
            .with_for_update()
        )
        if item is None or item.status == "deleted":
            raise AppError("RESOURCE_NOT_FOUND", "记忆不存在或已删除。", status_code=404)
        if item.revision != expected_revision:
            raise AppError("REVISION_CONFLICT", "记忆已更新，请重新加载后再操作。", status_code=409)
        if action == "edit":
            assert data is not None
            digest = hashlib.sha256(data.content.encode()).hexdigest()
            if item.source_run_id and await session.scalar(
                select(Memory.id).where(
                    Memory.source_run_id == item.source_run_id,
                    Memory.content_hash == digest,
                    Memory.id != item.id,
                )
            ):
                raise AppError(
                    "MEMORY_CONFLICT", "同一任务已有相同内容的候选，请处理已有项。", status_code=409
                )
            item.retired_contents = [*item.retired_contents, item.content]
            item.content, item.kind = data.content, data.kind
            item.content_hash = hashlib.sha256(item.content.encode()).hexdigest()
        elif action == "confirm":
            if item.status != "candidate":
                raise AppError("MEMORY_STATE_INVALID", "只有待确认记忆可以确认。", status_code=409)
            item.status, item.confirmed_at = "confirmed", datetime.now(UTC)
        else:
            item.retired_contents = [*item.retired_contents, item.content]
            item.content, item.status = "", "deleted"
        item.revision += 1
        await invalidate(session, actor)
        record(
            session,
            actor_id=actor.user_id,
            space_id=actor.space_id,
            action="memory." + action,
            resource_type="memory",
            resource_id=mid,
        )
        return MemorySummary.model_validate(item)
