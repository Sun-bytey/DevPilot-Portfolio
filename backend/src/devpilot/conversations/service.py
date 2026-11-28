from typing import Any
from uuid import UUID

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from devpilot.audit.service import record
from devpilot.auth.dependencies import ActorContext, resolve_actor
from devpilot.conversations.models import Conversation
from devpilot.conversations.schemas import (
    ContextClear,
    ConversationCreate,
    ConversationDetail,
    ConversationList,
    ConversationSummary,
    ConversationUpdate,
)
from devpilot.errors import AppError
from devpilot.idempotency import begin_action, finish_action
from devpilot.pagination import decode_cursor, encode_cursor
from devpilot.runs.models import NONTERMINAL, Message, Run


async def owned(
    session: AsyncSession,
    user_id: UUID,
    conversation_id: UUID,
    *,
    lock: bool = False,
) -> tuple[Conversation, ActorContext]:
    initial = await session.get(Conversation, conversation_id)
    if initial is None or initial.owner_id != user_id:
        raise AppError("RESOURCE_NOT_FOUND", "会话不存在或不可访问。", status_code=404)
    actor, _ = await resolve_actor(session, user_id, initial.space_id, lock=lock)
    statement = select(Conversation).where(Conversation.id == conversation_id)
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    conversation = await session.scalar(statement)
    assert conversation is not None
    return conversation, actor


async def create(
    session: AsyncSession,
    actor: ActorContext,
    data: ConversationCreate,
    key: str,
) -> ConversationSummary:
    async with session.begin():
        scope = f"space.{actor.space_id}.conversation.create"
        request_hash, stored = await begin_action(
            session, actor.user_id, scope, key, data.model_dump()
        )
        _, space = await resolve_actor(session, actor.user_id, actor.space_id, lock=True)
        if stored:
            return ConversationSummary.model_validate(stored.response_body)
        if space.archived_at:
            raise AppError("SPACE_ARCHIVED", "归档空间不允许创建会话。", status_code=409)
        item = Conversation(space_id=space.id, owner_id=actor.user_id, title=data.title)
        session.add(item)
        await session.flush()
        result = ConversationSummary.model_validate(item)
        finish_action(
            session,
            actor.user_id,
            scope,
            key,
            request_hash,
            item.id,
            result.model_dump(mode="json"),
            201,
        )
        record(
            session,
            actor_id=actor.user_id,
            space_id=space.id,
            action="conversation.create",
            resource_type="conversation",
            resource_id=item.id,
        )
        return result


async def list_conversations(
    session: AsyncSession,
    actor: ActorContext,
    limit: int,
    cursor: str | None,
) -> ConversationList:
    async with session.begin():
        await resolve_actor(session, actor.user_id, actor.space_id)
        statement = select(Conversation).where(
            Conversation.owner_id == actor.user_id, Conversation.space_id == actor.space_id
        )
        if cursor:
            statement = statement.where(
                tuple_(Conversation.created_at, Conversation.id) < decode_cursor(cursor)
            )
        rows = list(
            await session.scalars(
                statement.order_by(Conversation.created_at.desc(), Conversation.id.desc()).limit(
                    limit + 1
                )
            )
        )
        return ConversationList(
            items=[ConversationSummary.model_validate(row) for row in rows[:limit]],
            next_cursor=encode_cursor(rows[limit - 1].created_at, rows[limit - 1].id)
            if len(rows) > limit
            else None,
        )


async def detail(
    session: AsyncSession,
    user_id: UUID,
    cid: UUID,
    limit: int,
    cursor: str | None,
) -> ConversationDetail:
    from devpilot.runs.service import present

    async with session.begin():
        conversation, actor = await owned(session, user_id, cid)
        statement = select(Message).where(Message.conversation_id == cid)
        if cursor:
            statement = statement.where(
                tuple_(Message.created_at, Message.id) < decode_cursor(cursor)
            )
        messages = list(
            await session.scalars(
                statement.order_by(Message.created_at.desc(), Message.id.desc()).limit(limit + 1)
            )
        )
        items = []
        for message in messages[:limit]:
            body = message.content
            if message.role == "assistant":
                run = await session.get(Run, message.run_id)
                assert run is not None
                snapshot = await present(session, actor, run)
                if snapshot.source_unavailable:
                    body = "引用来源已不可用，回答内容已隐藏。"
            items.append(
                {
                    "id": str(message.id),
                    "run_id": str(message.run_id),
                    "role": message.role,
                    "content": body,
                    "created_at": message.created_at.isoformat(),
                }
            )
        summary = await visible_summary(session, actor, conversation)
        return ConversationDetail(
            **ConversationSummary.model_validate(conversation).model_dump(),
            messages=items,
            summary=summary,
            summary_source_manifest=conversation.summary_source_manifest if summary else {},
            context_start_message_id=conversation.context_start_message_id,
            next_cursor=encode_cursor(messages[limit - 1].created_at, messages[limit - 1].id)
            if len(messages) > limit
            else None,
        )


async def update(
    session: AsyncSession,
    user_id: UUID,
    cid: UUID,
    data: ConversationUpdate,
) -> ConversationSummary:
    async with session.begin():
        item, _ = await owned(session, user_id, cid, lock=True)
        _, space = await resolve_actor(session, user_id, item.space_id)
        if space.archived_at:
            raise AppError("SPACE_ARCHIVED", "归档空间不能修改会话。", status_code=409)
        if item.revision != data.expected_revision:
            raise AppError("REVISION_CONFLICT", "会话已更新，请刷新后重试。", status_code=409)
        item.title, item.revision = data.title, item.revision + 1
        return ConversationSummary.model_validate(item)


async def visible_summary(
    session: AsyncSession, actor: ActorContext, item: Conversation
) -> dict[str, Any] | None:
    import json

    from devpilot.memory.service import revision
    from devpilot.runs.service import available_evidence

    if item.summary is None:
        return None
    _, space = await resolve_actor(session, actor.user_id, actor.space_id)
    manifest = item.summary_source_manifest
    if (
        manifest.get("memory_revision") != await revision(session, actor)
        or manifest.get("acl_revision") != actor.acl_revision
        or manifest.get("corpus_revision") != space.corpus_revision
        or manifest.get("context_revision") != item.context_revision
    ):
        return None
    for rid in manifest.get("source_run_ids", []):
        run = await session.get(Run, UUID(rid))
        if run is None or run.owner_id != actor.user_id or run.space_id != actor.space_id:
            return None
        evidence, sources = await available_evidence(session, actor, run)
        if any(source.id not in sources for source in evidence):
            return None
    value: dict[str, Any] = json.loads(item.summary)
    return value


async def clear_context(
    session: AsyncSession, user_id: UUID, cid: UUID, data: ContextClear, key: str
) -> ConversationSummary:
    async with session.begin():
        item, actor = await owned(session, user_id, cid, lock=True)
        digest, stored = await begin_action(
            session, user_id, f"conversation.{cid}.clear", key, data.model_dump()
        )
        if stored:
            return ConversationSummary.model_validate(item)
        if item.context_revision != data.expected_context_revision:
            raise AppError("REVISION_CONFLICT", "会话上下文已变化，请重新加载。", status_code=409)
        _, space = await resolve_actor(session, user_id, actor.space_id)
        if space.archived_at:
            raise AppError("SPACE_ARCHIVED", "归档空间不能清空上下文。", status_code=409)
        if await session.scalar(
            select(Run.id).where(Run.conversation_id == cid, Run.status.in_(NONTERMINAL))
        ):
            raise AppError(
                "CONVERSATION_BUSY", "请在当前任务结束后清空会话上下文。", status_code=409
            )
        item.context_start_message_id = await session.scalar(
            select(Message.id)
            .where(Message.conversation_id == cid)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(1)
        )
        item.summary, item.summary_through_message_id, item.summary_source_manifest = None, None, {}
        item.context_revision += 1
        item.revision += 1
        record(
            session,
            actor_id=user_id,
            space_id=actor.space_id,
            action="conversation.clear_context",
            resource_type="conversation",
            resource_id=cid,
        )
        result = ConversationSummary.model_validate(item)
        finish_action(
            session,
            user_id,
            f"conversation.{cid}.clear",
            key,
            digest,
            cid,
            result.model_dump(mode="json"),
            200,
        )
        return result
