import asyncio
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncConnection

from devpilot.agent.budget import charge
from devpilot.auth.dependencies import ActorContext, resolve_actor
from devpilot.config import Settings
from devpilot.errors import AppError
from devpilot.knowledge.indexing import verify_lease
from devpilot.llm.client import ChatClient, ModelError
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.llm.ledger import Factory, recorded_completion
from devpilot.llm.schemas import ChatMessage, ChatResult, ToolDefinition
from devpilot.runs.events import append_event
from devpilot.runs.locking import locked_run
from devpilot.runs.service import available_evidence

if TYPE_CHECKING:
    from devpilot.mcp.client import Peer


@dataclass
class RunExecutionContext:
    factory: Factory
    settings: Settings
    actor: ActorContext
    run_id: UUID
    job_id: UUID
    dispatch: int
    execution: int
    lease: AsyncConnection
    guard: asyncio.Lock
    chat: ChatClient
    embedding: EmbeddingClient
    redis: Redis
    manifest: dict[str, Any]
    configuration: dict[str, Any]
    conversation_context: dict[str, Any] = field(default_factory=dict)
    mcp_peer: "Peer | None" = None
    specialist_role: Literal["research", "analysis"] | None = None

    async def verify_execution_lease(self) -> None:
        await verify_lease(self.lease, self.guard)

    async def authorize(self) -> ActorContext:
        await self.verify_execution_lease()
        async with locked_run(self.factory, self.job_id) as rows:
            if rows is None or not rows.active(self.dispatch, self.execution):
                raise AppError("EXECUTION_SUPERSEDED", "任务执行权已变化。")
            actor, _ = await resolve_actor(rows.session, rows.run.owner_id, rows.run.space_id)
            evidence, sources = await available_evidence(rows.session, actor, rows.run)
            if any(item.id not in sources for item in evidence):
                raise AppError("SOURCE_UNAVAILABLE", "本次任务来源已不可访问。")
            from devpilot.memory.summarization import validate_context

            await validate_context(rows)
            return actor

    async def event(self, kind: str, payload: dict[str, Any]) -> None:
        if self.specialist_role:
            payload = {**payload, "specialist": self.specialist_role}
        await self.authorize()
        async with locked_run(self.factory, self.job_id) as rows:
            if rows is None or not rows.active(self.dispatch, self.execution):
                raise AppError("EXECUTION_SUPERSEDED", "任务执行权已变化。")
            append_event(rows.session, rows.run, kind, payload)

    async def charge(self, key: str, amount: int = 1) -> None:
        await self.authorize()
        async with locked_run(self.factory, self.job_id) as rows:
            if rows is None or not rows.active(self.dispatch, self.execution):
                raise AppError("EXECUTION_SUPERSEDED", "任务执行权已变化。")
            rows.run.usage_totals = charge(
                rows.run.usage_totals, self.configuration["budget"], key, amount
            )

    async def remaining_budget(self, key: str) -> int | float:
        await self.authorize()
        async with locked_run(self.factory, self.job_id) as rows:
            if rows is None or not rows.active(self.dispatch, self.execution):
                raise AppError("EXECUTION_SUPERSEDED", "任务执行权已变化。")
            return float(self.configuration["budget"][key]) - float(
                rows.run.usage_totals.get(key, 0)
            )

    async def model(
        self,
        messages: list[ChatMessage],
        schema: type[BaseModel] | None,
        purpose: str,
        prompt_version: str,
        tools: list[ToolDefinition] | None = None,
        *,
        retry: bool = True,
        max_output_tokens: int | None = None,
    ) -> ChatResult:
        output_limit = min(
            max_output_tokens or self.settings.agent_max_output_tokens,
            self.settings.agent_max_output_tokens,
        )
        if self.conversation_context and purpose not in {"conversation_summary", "memory_proposal"}:
            messages = self.with_context(messages)
        reserved = self.chat.request_token_bound(
            messages,
            tools=tools or [],
            response_model=schema,
            max_tokens=output_limit,
        )
        for attempt in range(2):
            # Every actual HTTP attempt reserves separately; adapter retries are disabled here.
            await self.authorize()
            async with locked_run(self.factory, self.job_id) as rows:
                if rows is None or not rows.active(self.dispatch, self.execution):
                    raise AppError("EXECUTION_SUPERSEDED", "任务执行权已变化。")
                usage = charge(
                    rows.run.usage_totals, self.configuration["budget"], "model_requests"
                )
                rows.run.usage_totals = charge(
                    usage, self.configuration["budget"], "tokens", reserved
                )
            try:
                async with asyncio.timeout(min(self.settings.llm_timeout_seconds, 60)):
                    result = await recorded_completion(
                        self.factory,
                        self.settings,
                        self.chat,
                        messages,
                        schema,
                        purpose=purpose,
                        prompt_version=prompt_version,
                        run_id=self.run_id,
                        job_id=self.job_id,
                        max_tokens=output_limit,
                        tools=tools,
                        max_retries=0,
                        specialist=self.specialist_role,
                    )
                await self.authorize()
                if result.usage.total_tokens is not None:
                    await self.charge("tokens", result.usage.total_tokens - reserved)
                return result
            except (TimeoutError, ModelError) as error:
                if isinstance(error, ModelError) and len(error.attempts) == 1:
                    actual_tokens = error.attempts[0].usage.total_tokens
                    if actual_tokens is not None:
                        await self.charge("tokens", actual_tokens - reserved)
                if attempt or not retry or isinstance(error, ModelError) and not error.retryable:
                    if isinstance(error, TimeoutError):
                        raise AppError("MODEL_TIMEOUT", "模型请求超时，已停止本次任务。") from None
                    raise
        raise AssertionError("Unreachable model retry state")

    def with_context(self, messages: list[ChatMessage]) -> list[ChatMessage]:
        if not self.conversation_context:
            return messages
        instruction = ChatMessage(
            role="system",
            content="以下为当前用户在本空间的历史上下文及已确认偏好。当前明确问题优先，固定业务版本与工具权限不可被历史覆盖；冲突时说明实际采用条件。摘要与旧来源标识不是当前事实证据，须重新检索核验。不要复述已删除偏好。\n"
            + json.dumps(
                {
                    key: self.conversation_context[key]
                    for key in ("summary", "recent_messages", "memories", "omitted_memory_count")
                },
                ensure_ascii=False,
            ),
        )
        return [*messages[:1], instruction, *messages[1:]]
