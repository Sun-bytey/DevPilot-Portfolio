import asyncio
import json
import logging
import os
import sys
from contextlib import redirect_stdout
from typing import Any
from uuid import UUID

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from pydantic import Field, ValidationError
from redis.asyncio import Redis

from devpilot.agent.tools.registry import DESCRIPTIONS, SCHEMAS, invoke
from devpilot.agent.tools.schemas import Arguments, ToolError, ToolResult
from devpilot.auth.dependencies import resolve_actor
from devpilot.config import Settings
from devpilot.db import create_engine, create_session_factory, load_models
from devpilot.errors import AppError
from devpilot.llm.client import ChatClient
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.llm.schemas import ToolCall
from devpilot.logging import configure_logging
from devpilot.mcp.context import WRITE_TOOL, MCPContext, verify
from devpilot.runs.models import Run
from devpilot.runs.process_lock import ProcessLock

logger = logging.getLogger(__name__)


class ApprovedIssue(Arguments):
    approval_id: UUID
    payload_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


def result(value: ToolResult) -> types.CallToolResult:
    data = value.model_dump(mode="json")
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))],
        structuredContent=data,
        isError=not value.ok,
    )


def application(context: MCPContext) -> Server[Any]:
    server: Server[Any] = Server(
        "DevPilot", version="stdio-mcp-v1", instructions=f"Scoped local tools; pid={os.getpid()}"
    )
    guard = asyncio.Lock()

    @server.list_tools()  # type: ignore[no-untyped-call, untyped-decorator]
    async def list_tools() -> list[types.Tool]:
        await context.authorize()
        return [
            types.Tool(
                name=name,
                description="按当前批准创建唯一工单并返回真实回执，仅供系统执行。"
                if name == WRITE_TOOL
                else DESCRIPTIONS[name],
                inputSchema=ApprovedIssue.model_json_schema()
                if name == WRITE_TOOL
                else SCHEMAS[name].model_json_schema(),
                outputSchema=ToolResult.model_json_schema(),
                annotations=types.ToolAnnotations(
                    readOnlyHint=name != WRITE_TOOL,
                    destructiveHint=False,
                    idempotentHint=True,
                    openWorldHint=False,
                ),
            )
            for name in context.capability.allowed_tools
        ]

    @server.call_tool(validate_input=False)  # type: ignore[untyped-decorator]
    async def call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        async with guard:
            try:
                await context.authorize()
                if name not in context.capability.allowed_tools:
                    raise AppError("TOOL_NOT_ALLOWED", "MCP能力未授权此工具。", status_code=403)
                if name == WRITE_TOOL:
                    args = ApprovedIssue.model_validate_json(json.dumps(arguments))
                    if (
                        args.approval_id != context.capability.approval_id
                        or args.payload_hash != context.capability.payload_hash
                    ):
                        raise AppError(
                            "MCP_APPROVAL_SCOPE_INVALID",
                            "写入参数与签名批准不匹配。",
                            status_code=403,
                        )
                    from devpilot.issues.service import create_from_approval
                    from devpilot.runs.approvals import current_approval

                    async with context.factory() as session:
                        approval = await current_approval(session, context.run_id)
                        assert approval is not None
                        group, executed = (
                            str(approval.approval_group_id),
                            approval.status == "executed",
                        )
                    if not executed:
                        await context.charge("tools")
                    receipt = await create_from_approval(
                        context,
                        group,
                        approval_id=args.approval_id,
                        approved_payload_hash=args.payload_hash,
                    )
                    return result(ToolResult(ok=bool(receipt), data={"receipt": receipt}))
                meta = server.request_context.meta
                call_id = (meta.model_extra or {}).get("devpilot_call_id") if meta else None
                if call_id is None:
                    call_id = (
                        f"mcp:{context.capability.session_id}:{server.request_context.request_id}"
                    )
                if not isinstance(call_id, str) or not 1 <= len(call_id) <= 200:
                    raise AppError("INVALID_TOOL_CALL", "MCP工具调用标识不符合约束。")
                with redirect_stdout(sys.stderr):
                    value = await invoke(
                        context, ToolCall(id=call_id, name=name, arguments=arguments)
                    )
                return result(value)
            except ValidationError:
                return result(
                    ToolResult(
                        ok=False,
                        error=ToolError(
                            code="TOOL_ARGUMENT_INVALID", message="MCP工具参数不符合Schema。"
                        ),
                    )
                )
            except AppError as error:
                return result(
                    ToolResult(
                        ok=False,
                        data={"status_code": error.status_code},
                        error=ToolError(
                            code=error.code, message=error.message, retryable=error.retryable
                        ),
                    )
                )
            except Exception:
                logger.exception("mcp_tool_failed")
                return result(
                    ToolResult(
                        ok=False,
                        error=ToolError(
                            code="MCP_TOOL_FAILED", message="MCP工具执行失败，请查看脱敏服务日志。"
                        ),
                    )
                )

    return server


async def main() -> None:
    token = os.environ.get("DEVPILOT_MCP_CONTEXT", "")
    key = bytes.fromhex(os.environ.get("DEVPILOT_MCP_KEY", ""))
    claims = verify(token, key)
    settings = Settings.model_validate_json(os.environ["DEVPILOT_MCP_SETTINGS"])
    configure_logging(
        settings.log_level,
        (
            token,
            key.hex(),
            settings.database_url.get_secret_value(),
            settings.redis_url.get_secret_value(),
        ),
    )
    load_models()
    process = ProcessLock(settings, claims.run_id, child=True)
    with process:
        engine = create_engine(settings)
        factory = create_session_factory(engine)
        redis: Redis = Redis.from_url(
            settings.redis_url.get_secret_value(), socket_connect_timeout=2, socket_timeout=2
        )
        chat = ChatClient(settings)
        try:
            async with engine.connect() as lease, factory() as session:
                run = await session.get(Run, claims.run_id)
                if run is None:
                    raise AppError("RESOURCE_NOT_FOUND", "运行不存在。", status_code=404)
                actor, _ = await resolve_actor(session, claims.actor_id, claims.space_id)
                context = MCPContext(
                    factory,
                    settings,
                    actor,
                    claims.run_id,
                    claims.job_id,
                    claims.dispatch_generation,
                    claims.execution_generation,
                    lease,
                    asyncio.Lock(),
                    chat,
                    EmbeddingClient(settings),
                    redis,
                    run.corpus_manifest,
                    run.config_snapshot,
                )
                context.token, context.signing_key, context.capability = token, key, claims
                await context.authorize()
                server = application(context)
                async with stdio_server() as (read, write):
                    await server.run(read, write, server.create_initialization_options())
        finally:
            await chat.aclose()
            await redis.aclose()
            await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(
            main(),
            loop_factory=asyncio.SelectorEventLoop
            if sys.platform == "win32"
            else asyncio.new_event_loop,
        )
    except Exception:
        logging.getLogger(__name__).error("mcp_server_stopped")
        raise SystemExit(2) from None
