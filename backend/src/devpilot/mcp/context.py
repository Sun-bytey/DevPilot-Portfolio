import base64
import hashlib
import hmac
import time
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text

from devpilot.agent.context import RunExecutionContext
from devpilot.auth.dependencies import ActorContext, resolve_actor
from devpilot.errors import AppError
from devpilot.jobs.service import lock_key
from devpilot.runs.locking import locked_run
from devpilot.runs.service import available_evidence

ToolName = Literal[
    "search_knowledge",
    "read_document_excerpt",
    "search_issues",
    "get_issue",
    "create_approved_issue",
]
READ_TOOLS: tuple[ToolName, ...] = (
    "search_knowledge",
    "read_document_excerpt",
    "search_issues",
    "get_issue",
)
WRITE_TOOL: Literal["create_approved_issue"] = "create_approved_issue"


class Capability(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1] = 1
    session_id: UUID
    run_id: UUID
    job_id: UUID
    actor_id: UUID
    space_id: UUID
    allowed_tools: tuple[ToolName, ...]
    execution_generation: int = Field(ge=1)
    dispatch_generation: int = Field(ge=1)
    lease_backend_pid: int = Field(gt=0)
    issued_at: int
    expires_at: int
    approval_id: UUID | None = None
    payload_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def scope(self) -> "Capability":
        if not self.allowed_tools or len(set(self.allowed_tools)) != len(self.allowed_tools):
            raise ValueError("Invalid tool scope")
        write = WRITE_TOOL in self.allowed_tools
        if write and self.allowed_tools != (WRITE_TOOL,):
            raise ValueError("Write sessions have no model tools")
        if write != bool(self.approval_id and self.payload_hash):
            raise ValueError("Write scope requires an approval binding")
        if not write and (self.approval_id or self.payload_hash):
            raise ValueError("Read scope cannot carry write claims")
        if not 0 < self.expires_at - self.issued_at <= 900:
            raise ValueError("Invalid capability lifetime")
        return self


def sign(capability: Capability, key: bytes) -> str:
    if len(key) < 32:
        raise ValueError("Signing key must have at least 32 bytes")
    payload = base64.urlsafe_b64encode(capability.model_dump_json().encode()).rstrip(b"=")
    return payload.decode() + "." + hmac.new(key, payload, hashlib.sha256).hexdigest()


def verify(token: str, key: bytes, *, now: int | None = None) -> Capability:
    try:
        if len(key) < 32 or len(token) > 4096:
            raise ValueError
        payload, supplied = token.split(".")
        expected = hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, supplied):
            raise ValueError
        raw = base64.b64decode(payload + "=" * (-len(payload) % 4), altchars=b"-_", validate=True)
        claims = Capability.model_validate_json(raw)
    except (ValueError, TypeError):
        raise AppError("MCP_CONTEXT_INVALID", "MCP运行能力无效。", status_code=403) from None
    current = int(time.time()) if now is None else now
    if claims.expires_at <= current or claims.issued_at > current + 5:
        raise AppError(
            "MCP_CONTEXT_EXPIRED", "MCP运行能力已过期，请由执行器重新建立连接。", status_code=403
        )
    return claims


class MCPContext(RunExecutionContext):
    token: str
    signing_key: bytes
    capability: Capability

    async def verify_execution_lease(self) -> None:
        claims = verify(self.token, self.signing_key)
        key = lock_key(claims.run_id)
        async with self.guard:
            held = await self.lease.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory' "
                    "AND pid=:pid AND classid=:high AND objid=:low AND objsubid=1 AND granted)"
                ),
                {
                    "pid": claims.lease_backend_pid,
                    "high": (key >> 32) & 0xFFFFFFFF,
                    "low": key & 0xFFFFFFFF,
                },
            )
            await self.lease.commit()
        if not held:
            raise AppError("EXECUTION_SUPERSEDED", "MCP父执行锁已失效。", status_code=409)

    async def authorize(self) -> ActorContext:
        await self.verify_execution_lease()
        claims = self.capability
        async with locked_run(self.factory, self.job_id) as rows:
            if (
                rows is None
                or rows.run.owner_id != claims.actor_id
                or rows.run.space_id != claims.space_id
                or rows.run.id != claims.run_id
            ):
                raise AppError("MCP_CONTEXT_INVALID", "MCP身份与运行不匹配。", status_code=403)
            terminal = WRITE_TOOL in claims.allowed_tools and rows.run.status == "succeeded"
            if (
                rows.job.dispatch_generation != claims.dispatch_generation
                or rows.job.execution_generation != claims.execution_generation
                or rows.run.execution_generation != claims.execution_generation
                or not (terminal or rows.active(self.dispatch, self.execution))
            ):
                raise AppError(
                    "EXECUTION_SUPERSEDED", "MCP执行代次或运行状态已变化。", status_code=409
                )
            actor, _ = await resolve_actor(rows.session, claims.actor_id, claims.space_id)
            evidence, sources = await available_evidence(rows.session, actor, rows.run)
            if any(item.id not in sources for item in evidence):
                raise AppError("SOURCE_UNAVAILABLE", "本次任务来源已不可访问。")
            from devpilot.memory.summarization import validate_context

            await validate_context(rows)
            if WRITE_TOOL in claims.allowed_tools:
                from devpilot.runs.approvals import current_approval

                approval = await current_approval(rows.session, claims.run_id)
                if (
                    approval is None
                    or approval.id != claims.approval_id
                    or approval.payload_hash != claims.payload_hash
                    or approval.status not in {"approved", "executed"}
                ):
                    raise AppError(
                        "MCP_APPROVAL_SCOPE_INVALID", "MCP写能力与当前批准不匹配。", status_code=403
                    )
            return actor
