import json
import logging
import re
import secrets
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any
from uuid import uuid4

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.shared.exceptions import McpError
from pydantic import ValidationError
from sqlalchemy import text

from devpilot.agent.context import RunExecutionContext
from devpilot.agent.tools.schemas import ToolResult
from devpilot.config import PROJECT_ROOT
from devpilot.errors import AppError
from devpilot.llm.schemas import ToolCall
from devpilot.mcp.context import READ_TOOLS, WRITE_TOOL, Capability, sign

logger = logging.getLogger(__name__)
REQUEST_TIMEOUT = timedelta(seconds=30)


class Peer:
    def __init__(self, session: ClientSession, capability: Capability, pid: int):
        self.session, self.capability, self.pid = session, capability, pid

    async def invoke(self, call: ToolCall) -> ToolResult:
        return await self.call(call.name, call.arguments, call.id)

    async def call(self, name: str, arguments: dict[str, Any], call_id: str) -> ToolResult:
        try:
            reply = await self.session.call_tool(
                name, arguments, meta={"devpilot_call_id": call_id}
            )
        except McpError:
            raise AppError(
                "MCP_TRANSPORT_LOST", "MCP工具连接中断或响应超时。", retryable=True
            ) from None
        try:
            value = ToolResult.model_validate(reply.structuredContent)
        except ValidationError:
            raise AppError("MCP_PROTOCOL_INVALID", "MCP工具没有返回有效的结构化结果。") from None
        if reply.isError == value.ok:
            raise AppError("MCP_PROTOCOL_INVALID", "MCP工具的结果状态不一致。")
        if value.error and "status_code" in value.data:
            raise AppError(
                value.error.code,
                value.error.message,
                status_code=int(value.data.get("status_code", 409)),
                retryable=value.error.retryable,
            )
        return value

    async def create_approved_issue(self) -> dict[str, str]:
        value = await self.call(
            WRITE_TOOL,
            {
                "approval_id": str(self.capability.approval_id),
                "payload_hash": self.capability.payload_hash,
            },
            "approved:" + str(self.capability.approval_id),
        )
        if not value.ok:
            raise AppError(
                value.error.code if value.error else "APPROVAL_STATE_INVALID", "MCP批准写入未完成。"
            )
        receipt: dict[str, str] = value.data["receipt"]
        return receipt


@asynccontextmanager
async def connect(context: RunExecutionContext, *, write: bool = False) -> AsyncIterator[Peer]:
    if write and context.specialist_role:
        raise AppError("SPECIALIST_TOOL_NOT_ALLOWED", "子任务不能建立写连接。", status_code=403)
    actor = await context.authorize()
    async with context.guard:
        pid = await context.lease.scalar(text("SELECT pg_backend_pid()"))
        await context.lease.commit()
    approval_id, payload_hash = None, None
    if write:
        from devpilot.runs.approvals import current_approval

        async with context.factory() as session:
            approval = await current_approval(session, context.run_id)
            if approval is None or approval.status != "approved":
                raise AppError("APPROVAL_STATE_INVALID", "当前任务没有可执行的批准。")
            approval_id, payload_hash = approval.id, approval.payload_hash
    now = int(time.time())
    capability = Capability(
        session_id=uuid4(),
        run_id=context.run_id,
        job_id=context.job_id,
        actor_id=actor.user_id,
        space_id=actor.space_id,
        allowed_tools=(WRITE_TOOL,) if write else READ_TOOLS,
        execution_generation=context.execution,
        dispatch_generation=context.dispatch,
        lease_backend_pid=int(pid or 0),
        issued_at=now,
        expires_at=now + 900,
        approval_id=approval_id,
        payload_hash=payload_hash,
    )
    key = secrets.token_bytes(32)
    settings = context.settings.model_dump(mode="json")
    settings.update(
        database_url=context.settings.database_url.get_secret_value(),
        redis_url=context.settings.redis_url.get_secret_value(),
        llm_api_key="",
    )
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "devpilot.mcp.server"],
        cwd=PROJECT_ROOT,
        env={
            "PYTHONUTF8": "1",
            "PYTHONUNBUFFERED": "1",
            "PROJECT_ROOT": str(PROJECT_ROOT),
            "DEVPILOT_MCP_CONTEXT": sign(capability, key),
            "DEVPILOT_MCP_KEY": key.hex(),
            "DEVPILOT_MCP_SETTINGS": json.dumps(settings, ensure_ascii=False),
        },
    )
    log_root = PROJECT_ROOT / "var/logs"
    log_root.mkdir(parents=True, exist_ok=True)
    pending: BaseException | None = None
    child_pid = None
    try:
        with (log_root / f"mcp-{context.run_id}-{capability.session_id}.log").open(
            "w+", encoding="utf-8"
        ) as errors:
            async with (
                stdio_client(parameters, errlog=errors) as (read, output),
                ClientSession(read, output, read_timeout_seconds=REQUEST_TIMEOUT) as session,
            ):
                initialized = await session.initialize()
                match = re.fullmatch(
                    r"Scoped local tools; pid=(\d+)", initialized.instructions or ""
                )
                if initialized.serverInfo.name != "DevPilot" or not match:
                    raise AppError("MCP_PROTOCOL_INVALID", "MCP子进程身份不符合预期。")
                child_pid = int(match.group(1))
                listed = await session.list_tools()
                if {item.name for item in listed.tools} != set(capability.allowed_tools):
                    raise AppError("MCP_PROTOCOL_INVALID", "MCP工具范围与运行能力不一致。")
                logger.info(
                    "mcp_session_opened",
                    extra={
                        "run_id": str(context.run_id),
                        "fields": {"pid": child_pid, "tools": list(capability.allowed_tools)},
                    },
                )
                try:
                    yield Peer(session, capability, child_pid)
                except BaseException as error:
                    pending = error
    except Exception:
        raise AppError(
            "MCP_TRANSPORT_LOST",
            "MCP子进程或协议连接中断，需确认退出后恢复本任务。",
            retryable=True,
        ) from None
    finally:
        logger.info(
            "mcp_session_closed",
            extra={"run_id": str(context.run_id), "fields": {"pid": child_pid}},
        )
    if pending is not None:
        raise pending
