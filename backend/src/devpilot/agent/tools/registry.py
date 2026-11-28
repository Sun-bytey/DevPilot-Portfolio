import asyncio
import json
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ValidationError
from sqlalchemy import select

from devpilot.agent.context import RunExecutionContext
from devpilot.agent.tools import issues, knowledge
from devpilot.agent.tools.schemas import (
    GetIssue,
    ProposeIssue,
    ReadExcerpt,
    SearchIssues,
    SearchKnowledge,
    ToolError,
    ToolResult,
)
from devpilot.errors import AppError
from devpilot.llm.schemas import ToolCall, ToolDefinition
from devpilot.runs.locking import locked_run
from devpilot.runs.models import ToolObservation
from devpilot.spaces.models import Role

SCHEMAS: dict[str, type[BaseModel]] = {
    "search_knowledge": SearchKnowledge,
    "read_document_excerpt": ReadExcerpt,
    "search_issues": SearchIssues,
    "get_issue": GetIssue,
    "propose_issue": ProposeIssue,
}
DESCRIPTIONS = {
    "search_knowledge": "检索本次固定业务版本与权限范围内的研发资料，返回证据 E 标签。",
    "read_document_excerpt": "读取限定原文，使用 evidence_id 或版本与准确 locator。",
    "search_issues": "搜索当前空间的工单摘要；再用 get_issue 读取详情作为证据。",
    "get_issue": "读取当前空间工单的具体修订，返回观察时间与证据 E 标签。",
    "propose_issue": "校验包含引用、复现步骤和验收标准的草稿候选；返回候选，不创建工单。",
}


def definitions(role: Role) -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name=name, description=DESCRIPTIONS[name], parameters=schema.model_json_schema()
        )
        for name, schema in SCHEMAS.items()
        if role != Role.VIEWER or name != "propose_issue"
    ]


async def invoke(context: RunExecutionContext, call: ToolCall) -> ToolResult:
    if context.specialist_role and call.name not in {
        "search_knowledge",
        "read_document_excerpt",
        "search_issues",
        "get_issue",
    }:
        raise AppError("SPECIALIST_TOOL_NOT_ALLOWED", "子任务只能调用已授权的只读工具。")
    if context.mcp_peer and call.name in {
        "search_knowledge",
        "read_document_excerpt",
        "search_issues",
        "get_issue",
    }:
        return await context.mcp_peer.invoke(call)
    actor = await context.authorize()
    async with context.factory() as session:
        replay = await session.scalar(
            select(ToolObservation).where(
                ToolObservation.run_id == context.run_id, ToolObservation.call_id == call.id
            )
        )
    if replay:
        if replay.name != call.name or replay.arguments != call.arguments:
            raise AppError("INVALID_TOOL_CALL", "工具标识与已保存请求不一致。")
        await context.authorize()
        await context.event(
            "tool_completed", {"call_id": call.id, "name": call.name, "replayed": True}
        )
        return ToolResult.model_validate(replay.result)
    await context.charge("tools")
    if len(call.id) > 200 or len(call.name) > 64:
        raise AppError("INVALID_TOOL_CALL", "工具调用标识不合法。")
    await context.event("tool_started", {"call_id": call.id, "name": call.name})
    result: ToolResult
    if call.name not in SCHEMAS:
        result = ToolResult(
            ok=False, error=ToolError(code="TOOL_NOT_ALLOWED", message="工具不在白名单中。")
        )
    elif actor.role == Role.VIEWER and call.name == "propose_issue":
        raise AppError("PERMISSION_DENIED", "只读成员不能生成工单候选。", status_code=403)
    else:
        try:
            args = SCHEMAS[call.name].model_validate_json(json.dumps(call.arguments))
        except ValidationError as error:
            feedback = "; ".join(
                item["msg"] for item in error.errors(include_input=False, include_url=False)[:3]
            )
            result = ToolResult(
                ok=False,
                error=ToolError(
                    code="TOOL_ARGUMENT_INVALID", message="工具参数不符合 Schema：" + feedback
                ),
            )
        else:
            async with context.factory() as session:
                previous = await session.scalar(
                    select(ToolObservation)
                    .where(
                        ToolObservation.run_id == context.run_id,
                        ToolObservation.name == call.name,
                        ToolObservation.arguments == call.arguments,
                    )
                    .order_by(ToolObservation.created_at.desc())
                    .limit(1)
                )
            if previous and previous.result["ok"]:
                result = ToolResult.model_validate(previous.result)
            else:
                for attempt in range(2):
                    try:
                        async with asyncio.timeout(context.settings.agent_tool_timeout_seconds):
                            result = await execute(context, call.name, args)
                        break
                    except TimeoutError:
                        if attempt:
                            result = ToolResult(
                                ok=False,
                                error=ToolError(
                                    code="TOOL_TIMEOUT", message="工具读取超时。", retryable=True
                                ),
                            )
                        else:
                            await context.charge("tools")
                            await context.event(
                                "tool_retry", {"call_id": call.id, "name": call.name, "attempt": 2}
                            )
                    except AppError as error:
                        if error.status_code in {401, 403, 404} or error.code in {
                            "SOURCE_UNAVAILABLE",
                            "EXECUTION_SUPERSEDED",
                            "AGENT_BUDGET_EXCEEDED",
                        }:
                            raise
                        result = ToolResult(
                            ok=False, error=ToolError(code=error.code, message=error.message)
                        )
                        break
    await context.authorize()
    async with locked_run(context.factory, context.job_id) as rows:
        if rows is None or not rows.active(context.dispatch, context.execution):
            raise AppError("EXECUTION_SUPERSEDED", "任务执行权已变化。")
        exists = await rows.session.scalar(
            select(ToolObservation.id).where(
                ToolObservation.run_id == context.run_id,
                ToolObservation.call_id == call.id,
            )
        )
        if exists:
            raise AppError("DUPLICATE_TOOL_CALL", "模型重复使用了工具调用标识。")
        rows.session.add(
            ToolObservation(
                id=uuid4(),
                run_id=context.run_id,
                call_id=call.id,
                name=call.name,
                arguments=call.arguments,
                result=result.model_dump(mode="json"),
                execution_generation=context.execution,
            )
        )
    await context.event(
        "tool_completed",
        {
            "call_id": call.id,
            "name": call.name,
            "ok": result.ok,
            "error_code": result.error.code if result.error else None,
            "evidence_ids": result.evidence_ids,
            "truncated": result.truncated,
        },
    )
    return result


async def execute(context: RunExecutionContext, name: str, args: Any) -> ToolResult:
    if name == "search_knowledge":
        return await knowledge.search_knowledge(context, args)
    if name == "read_document_excerpt":
        return await knowledge.read_document_excerpt(context, args)
    if name == "search_issues":
        return await issues.search_issues(context, args)
    if name == "get_issue":
        return await issues.get_issue(context, args)
    return await issues.propose_issue(context, args)
