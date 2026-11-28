import hashlib
import json
import re
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select, tuple_

from devpilot.agent.context import RunExecutionContext
from devpilot.auth.dependencies import ActorContext
from devpilot.conversations.models import Conversation
from devpilot.errors import AppError
from devpilot.llm.client import ModelError
from devpilot.llm.schemas import ChatMessage
from devpilot.memory.models import Memory
from devpilot.memory.schemas import ConversationDigest, MemoryProposals
from devpilot.memory.service import revision
from devpilot.runs.locking import RunRows, locked_run
from devpilot.runs.models import Message, Run
from devpilot.runs.service import available_evidence
from devpilot.spaces.models import Role

PROMPTS = Path(__file__).parents[1] / "agent/prompts"
PREFERENCE = re.compile(
    r"请记住|记住我的|以后.{0,30}(?:请|使用|回答|需要|采用)|今后|长期偏好|"
    r"默认.{0,20}(?:中文|英文|格式|步骤)|remember\s|from now on|always\s",
    re.I,
)


def snapshot() -> dict[str, Any]:
    return {
        "context_protocol": "conversation-memory-v1",
        "context_prompt_hashes": {
            name: hashlib.sha256((PROMPTS / (name + ".md")).read_bytes()).hexdigest()
            for name in ("summary.v1", "memory_proposal.v1")
        },
    }


async def validate_context(rows: RunRows) -> None:
    saved = rows.run.context_snapshot
    if not saved:
        return
    actor = ActorContext(rows.run.owner_id, rows.run.space_id, Role.MEMBER, 0)
    conversation = await rows.session.get(Conversation, rows.run.conversation_id)
    if (
        conversation is None
        or conversation.context_revision != saved["context_revision"]
        or await revision(rows.session, actor) != saved["memory_revision"]
    ):
        raise AppError("CONTEXT_CHANGED", "会话上下文或记忆已更新，请新建任务。")
    for rid in saved["source_run_ids"]:
        run = await rows.session.get(Run, UUID(rid))
        if run is None or run.owner_id != actor.user_id or run.space_id != actor.space_id:
            raise AppError("SOURCE_UNAVAILABLE", "会话摘要来源已不可访问。")
        evidence, sources = await available_evidence(rows.session, actor, run)
        if any(item.id not in sources for item in evidence):
            raise AppError("SOURCE_UNAVAILABLE", "会话摘要来源已不可访问。")


async def prepare(context: RunExecutionContext) -> dict[str, Any]:
    actor = await context.authorize()
    async with context.factory() as session, session.begin():
        run = await session.get(Run, context.run_id)
        assert run is not None
        if run.context_snapshot:
            return run.context_snapshot
        conversation = await session.get(Conversation, run.conversation_id)
        assert conversation is not None
        memory_revision = await revision(session, actor)
        memories = list(
            await session.scalars(
                select(Memory)
                .where(Memory.space_id == actor.space_id, Memory.user_id == actor.user_id)
                .order_by(Memory.created_at, Memory.id)
            )
        )
        retired = [value for item in memories for value in item.retired_contents]
        start = (
            await session.get(Message, conversation.context_start_message_id)
            if conversation.context_start_message_id
            else None
        )
        statement = select(Message).where(
            Message.conversation_id == conversation.id,
            Message.role == "user",
            Message.run_id != run.id,
        )
        if start:
            statement = statement.where(
                tuple_(Message.created_at, Message.id) > (start.created_at, start.id)
            )
        messages = list(await session.scalars(statement.order_by(Message.created_at, Message.id)))
        history: list[dict[str, Any]] = []
        source_ids: list[str] = []
        evidence_ids: list[str] = []
        for message in messages:
            previous = await session.get(Run, message.run_id)
            if previous is None:
                continue
            evidence, sources = await available_evidence(session, actor, previous)
            if any(item.id not in sources for item in evidence):
                continue
            body = "\n".join(
                part
                for part in re.split(r"[。！？\n]", message.content)
                if not PREFERENCE.search(part)
                and not any(value and value in part for value in retired)
            )
            if body.strip():
                history.append(
                    {
                        "message_id": str(message.id),
                        "run_id": str(message.run_id),
                        "content": body,
                        "product_version": previous.corpus_manifest.get("product_version"),
                        "evidence_ids": [str(item.id) for item in evidence],
                    }
                )
                source_ids.append(str(previous.id))
                evidence_ids.extend(str(item.id) for item in evidence)
        confirmed = [
            {
                "id": str(item.id),
                "revision": item.revision,
                "kind": item.kind,
                "content": item.content,
            }
            for item in memories
            if item.status == "confirmed"
        ]
        selected_memories: list[dict[str, Any]] = []
        for item in confirmed:
            if len(json.dumps([*selected_memories, item], ensure_ascii=False).encode()) <= 3000:
                selected_memories.append(item)
        recent = history[-6:]
        while recent and len(json.dumps(recent, ensure_ascii=False).encode()) > 4000:
            recent.pop(0)
        older = history[: len(history) - len(recent)]
        summary_evidence_ids = list(
            dict.fromkeys(value for item in older for value in item["evidence_ids"])
        )
        metadata = {
            "context_revision": conversation.context_revision,
            "memory_revision": memory_revision,
            "acl_revision": actor.acl_revision,
            "corpus_revision": context.manifest["corpus_revision"],
            "memory_manifest": [
                {"id": item["id"], "revision": item["revision"]} for item in selected_memories
            ],
        }
        cached = conversation.summary_source_manifest
        digest = None
        through = None
        if older:
            through = older[-1]["message_id"]
            if (
                conversation.summary
                and all(cached.get(key) == value for key, value in metadata.items())
                and cached.get("through_message_id") == through
                and cached.get("evidence_ids") == summary_evidence_ids
            ):
                digest = json.loads(conversation.summary)
            else:
                prior = None
                remaining = older
                if conversation.summary and all(
                    cached.get(key) == value for key, value in metadata.items()
                ):
                    covered = next(
                        (
                            i
                            for i, item in enumerate(older)
                            if item["message_id"] == cached.get("through_message_id")
                        ),
                        None,
                    )
                    if covered is not None:
                        prior, remaining = json.loads(conversation.summary), older[covered + 1 :]
                payload = {
                    "previous_summary": prior,
                    "messages": remaining,
                    "allowed_evidence_ids": summary_evidence_ids,
                }
                if len(json.dumps(payload, ensure_ascii=False).encode()) > 12000:
                    raise AppError(
                        "CONTEXT_TOO_LONG",
                        "待摘要历史超出本次上下文预算，请清空会话上下文后重新提问。",
                    )
                reply = await context.model(
                    [
                        ChatMessage(
                            role="system", content=(PROMPTS / "summary.v1.md").read_text("utf-8")
                        ),
                        ChatMessage(role="user", content=json.dumps(payload, ensure_ascii=False)),
                    ],
                    ConversationDigest,
                    "conversation_summary",
                    "summary.v1",
                    retry=False,
                )
                parsed = ConversationDigest.model_validate(reply.structured)
                if not set(parsed.evidence_ids).issubset(summary_evidence_ids):
                    raise AppError("INVALID_CITATION", "摘要包含未授权的来源标识。")
                digest = parsed.model_dump(mode="json")
        result = {
            **metadata,
            "summary": digest,
            "recent_messages": recent,
            "memories": selected_memories,
            "omitted_memory_count": len(confirmed) - len(selected_memories),
            "source_run_ids": source_ids,
            "evidence_ids": evidence_ids,
            "through_message_id": through,
        }
    await context.authorize()
    async with locked_run(context.factory, context.job_id) as rows:
        if rows is None or not rows.active(context.dispatch, context.execution):
            raise AppError("EXECUTION_SUPERSEDED", "任务执行权已变化。")
        conversation = await rows.session.get(Conversation, rows.run.conversation_id)
        assert conversation is not None
        if (
            conversation.context_revision != metadata["context_revision"]
            or await revision(rows.session, actor) != memory_revision
        ):
            raise AppError("CONTEXT_CHANGED", "准备上下文期间记忆或会话已变化。")
        rows.run.context_snapshot = result
        await validate_context(rows)
        if digest is not None:
            conversation.summary = json.dumps(digest, ensure_ascii=False)
            conversation.summary_through_message_id = UUID(through) if through else None
            conversation.summary_source_manifest = {
                **metadata,
                "evidence_ids": summary_evidence_ids,
                "source_run_ids": [item["run_id"] for item in older],
                "covered_message_ids": [item["message_id"] for item in older],
                "through_message_id": through,
                **snapshot(),
            }
        return result


async def propose(context: RunExecutionContext, question: str) -> None:
    if not PREFERENCE.search(question):
        return
    async with locked_run(context.factory, context.job_id) as rows:
        if (
            rows is None
            or not rows.active(context.dispatch, context.execution)
            or rows.run.memory_proposal_attempted
        ):
            return
        rows.run.memory_proposal_attempted = True
    try:
        reply = await context.model(
            [
                ChatMessage(
                    role="system", content=(PROMPTS / "memory_proposal.v1.md").read_text("utf-8")
                ),
                ChatMessage(role="user", content=question),
            ],
            MemoryProposals,
            "memory_proposal",
            "memory_proposal.v1",
            retry=False,
        )
        proposals = MemoryProposals.model_validate(reply.structured)
        await context.authorize()
        async with locked_run(context.factory, context.job_id) as rows:
            if rows is None or not rows.active(context.dispatch, context.execution):
                return
            for item in proposals.items:
                digest = hashlib.sha256(item.content.encode()).hexdigest()
                existing = await rows.session.scalar(
                    select(Memory.id).where(
                        Memory.source_run_id == context.run_id, Memory.content_hash == digest
                    )
                )
                if not existing:
                    rows.session.add(
                        Memory(
                            space_id=rows.run.space_id,
                            user_id=rows.run.owner_id,
                            kind=item.kind,
                            content=item.content,
                            content_hash=digest,
                            status="candidate",
                            source_run_id=rows.run.id,
                        )
                    )
                    await rows.session.flush()
    except (AppError, ModelError, ValidationError):
        await context.event(
            "memory.proposal_failed", {"message": "偏好候选提取未完成，本次业务处理继续。"}
        )
