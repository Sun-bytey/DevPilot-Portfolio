import asyncio
import json
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select

from devpilot.agent.compact import compact_report, excerpt
from devpilot.agent.context import RunExecutionContext
from devpilot.agent.state import ResearchResult, SpecialistAnalysis, SpecialistTask
from devpilot.agent.tools.registry import definitions, invoke
from devpilot.agent.tools.schemas import ToolResult
from devpilot.errors import AppError
from devpilot.llm.client import ModelError
from devpilot.llm.schemas import ChatMessage, ToolCall
from devpilot.mcp.context import READ_TOOLS
from devpilot.runs.models import Evidence
from devpilot.runs.schemas import Fact

LOCAL_ERRORS = {
    "MODEL_TIMEOUT",
    "MODEL_SCHEMA_INVALID",
    "INVALID_CITATION",
    "INVALID_TOOL_CALL",
    "SPECIALIST_TOOL_NOT_ALLOWED",
    "SPECIALIST_OUTPUT_INVALID",
}
TOOL_BATCH_LIMIT = 2


def observation(value: ToolResult) -> str:
    bounded = value.model_copy(deep=True)
    for field in ("snapshot", "excerpt"):
        text = bounded.data.get(field)
        if isinstance(text, str) and len(text) > 1000:
            bounded.data[field], bounded.truncated = text[:1000], True
    hits = bounded.data.get("hits", [])
    for hit in hits:
        if len(hit.get("excerpt", "")) > 400:
            hit["excerpt"], bounded.truncated = hit["excerpt"][:400], True
    return bounded.model_dump_json()


async def known_sources(context: RunExecutionContext, labels: set[str]) -> list[Evidence]:
    if not labels:
        return []
    async with context.factory() as session:
        return list(
            await session.scalars(
                select(Evidence)
                .where(Evidence.run_id == context.run_id, Evidence.label.in_(labels))
                .order_by(Evidence.label)
            )
        )


def cited_facts(value: ResearchResult) -> list[Fact]:
    return (
        [*value.facts, *value.hypotheses, *value.contradictions]
        if isinstance(value, SpecialistAnalysis)
        else value.facts
    )


async def execute_specialist(
    context: RunExecutionContext,
    task: SpecialistTask,
    dependencies: dict[str, Any],
    result_guard: asyncio.Lock,
) -> dict[str, Any]:
    from devpilot.agent.graph import PROMPTS

    role = task.role
    await context.event("specialist.started", {"task": task.task, "depends_on": task.depends_on})
    allowed = {
        label
        for value in dependencies.values()
        if value["status"] == "succeeded"
        for label in value["result"]["evidence_ids"]
    }
    prompt = "research.v1" if role == "research" else "specialist_analysis.v3"
    decision_prompt = "research_decide.v1" if role == "research" else "specialist_decide.v4"
    await context.authorize()
    source_refs = [
        {
            "evidence_id": source.label,
            "kind": source.kind,
            **({"issue_id": str(source.issue_id)} if source.issue_id else {}),
        }
        for source in await known_sources(context, allowed)
    ]
    decision_input = {
        "task": task.task,
        "dependencies": dependencies,
        **({"source_refs": source_refs} if source_refs else {}),
        "tool_batch_limit": TOOL_BATCH_LIMIT,
        "product_version": context.manifest["product_version"],
    }
    messages = [
        ChatMessage(
            role="system", content=(PROMPTS / (decision_prompt + ".md")).read_text("utf-8")
        ),
        ChatMessage(
            role="user",
            content=json.dumps(decision_input, ensure_ascii=False),
        ),
    ]
    outcomes = []
    skipped_batch = None
    rejected_batch = False
    executed_rounds = 0
    rejected_claims = 0
    status, error_code, validated = "succeeded", None, None
    try:
        actor = await context.authorize()
        tools = [item for item in definitions(actor.role) if item.name in READ_TOOLS]
        # Two executed read rounds, plus one decision turn for an over-limit reselection.
        for step in range(3):
            await context.charge("steps")
            reply = await context.model(
                messages,
                None,
                f"{role}_decide",
                decision_prompt,
                tools,
                retry=False,
                max_output_tokens=512,
            )
            if any(call.name not in READ_TOOLS for call in reply.tool_calls):
                raise AppError("SPECIALIST_TOOL_NOT_ALLOWED", "子任务请求了未授权工具。")
            call_count = len(reply.tool_calls)
            if call_count > TOOL_BATCH_LIMIT and not rejected_batch:
                rejected_batch = True
                await context.event(
                    "specialist.tool_batch_rejected",
                    {"reason": "too_many_calls", "call_count": call_count},
                )
                feedback = ChatMessage(
                    role="user",
                    content=json.dumps(
                        {**decision_input, "tool_batch_rejected": "too_many_calls"},
                        ensure_ascii=False,
                    ),
                )
                if any(message.role == "tool" for message in messages):
                    messages.append(feedback)
                else:
                    messages[-1] = feedback
                continue
            if call_count > TOOL_BATCH_LIMIT:
                skipped_batch = "too_many_calls"
            elif len({call.id[:128] for call in reply.tool_calls}) != call_count:
                skipped_batch = "duplicate_ids"
            if skipped_batch:
                await context.event(
                    "specialist.tool_batch_skipped",
                    {"reason": skipped_batch, "call_count": call_count},
                )
                if not allowed:
                    raise AppError("INVALID_TOOL_CALL", "子任务返回过量或重复的工具调用。")
                break
            if not reply.tool_calls:
                break
            messages.append(
                ChatMessage(
                    role="assistant",
                    content=reply.content,
                    tool_calls=reply.tool_calls,
                    reasoning_content=reply.reasoning_content,
                )
            )
            for call in reply.tool_calls:
                scoped = ToolCall(
                    id=f"multi:{role}:{step}:{call.id[:128]}",
                    name=call.name,
                    arguments=call.arguments,
                )
                result = await invoke(context, scoped)
                outcomes.append(
                    {
                        "name": call.name,
                        "ok": result.ok,
                        "error": result.error.model_dump(mode="json") if result.error else None,
                        "evidence_ids": result.evidence_ids,
                        "truncated": result.truncated,
                    }
                )
                allowed.update(result.evidence_ids)
                messages.append(
                    ChatMessage(role="tool", tool_call_id=call.id, content=observation(result))
                )
            executed_rounds += 1
            if rejected_batch or executed_rounds >= 2:
                break
        await context.authorize()
        sources = await known_sources(context, allowed)
        source_labels = {source.label for source in sources}
        schema = ResearchResult if role == "research" else SpecialistAnalysis
        result_payload = {
            "task": task.task,
            "dependencies": {
                name: {**item, "result": compact_report(item["result"])}
                if role == "analysis" and item["status"] == "succeeded"
                else item
                for name, item in dependencies.items()
            },
            "product_version": context.manifest["product_version"],
            "tool_outcomes": outcomes,
            **({"tool_batch_skipped": skipped_batch} if skipped_batch else {}),
            "sources": [
                {
                    "evidence_id": source.label,
                    "kind": source.kind,
                    "excerpt": excerpt(source.excerpt, 600)
                    if role == "analysis"
                    else source.excerpt[:1000],
                    "locator": source.locator,
                }
                for source in sources
            ],
        }
        instructions = ChatMessage(
            role="system", content=(PROMPTS / (prompt + ".md")).read_text("utf-8")
        )
        async with result_guard:
            for attempt in range(2):
                try:
                    reply = await context.model(
                        [
                            instructions,
                            ChatMessage(
                                role="user",
                                content=json.dumps(
                                    result_payload, ensure_ascii=False, separators=(",", ":")
                                ),
                            ),
                        ],
                        schema,
                        f"{role}_result",
                        prompt,
                        retry=False,
                        max_output_tokens=900,
                    )
                except ModelError as error:
                    if error.code != "MODEL_SCHEMA_INVALID":
                        raise
                    diagnostic = {
                        "reason": error.details["reason"],
                        "issues": error.details.get("issues", []),
                    }
                    await context.event(
                        "specialist.schema_invalid", {"attempt": attempt + 1, **diagnostic}
                    )
                    if attempt:
                        raise
                    result_payload["schema_feedback"] = diagnostic
                else:
                    break
        value = schema.model_validate(reply.structured)
        facts = cited_facts(value)
        used = list(dict.fromkeys(label for fact in facts for label in fact.evidence_ids))
        if isinstance(value, SpecialistAnalysis):
            value.facts = [
                claim for claim in value.facts if set(claim.evidence_ids) <= source_labels
            ]
            value.hypotheses = [
                claim for claim in value.hypotheses if set(claim.evidence_ids) <= source_labels
            ]
            value.contradictions = [
                claim for claim in value.contradictions if set(claim.evidence_ids) <= source_labels
            ]
            retained = cited_facts(value)
            rejected_claims = len(facts) - len(retained)
            derived = list(
                dict.fromkeys(label for claim in retained for label in claim.evidence_ids)
            )
            if rejected_claims or derived != value.evidence_ids:
                await context.event(
                    "specialist.citations_reconciled",
                    {"discarded_claims": rejected_claims, "evidence_ids": derived},
                )
            if rejected_claims and not retained:
                raise AppError("INVALID_CITATION", "分析没有保留可引用的陈述。")
            value.evidence_ids = derived
        elif (
            set(used) != set(value.evidence_ids)
            or not set(used) <= source_labels
            or len(value.evidence_ids) != len(set(value.evidence_ids))
        ):
            raise AppError("INVALID_CITATION", "子任务引用不属于其可访问的证据。")
        if not facts and not value.gaps:
            raise AppError("SPECIALIST_OUTPUT_INVALID", "子任务既未提供证据也未说明缺口。")
        await context.authorize()
    except (AppError, ValidationError) as error:
        code = error.code if isinstance(error, AppError) else "SPECIALIST_OUTPUT_INVALID"
        if code not in LOCAL_ERRORS and not (isinstance(error, ModelError) and error.retryable):
            raise
        await context.event("specialist.failed", {"code": code})
        status, error_code = "failed", code
    else:
        await context.event(
            "specialist.completed", {"evidence_ids": value.evidence_ids, "gaps": value.gaps}
        )
        validated = value.model_dump(mode="json")
    return {
        "status": status,
        "error": error_code,
        "result": validated,
        "tool_batch_skipped": skipped_batch,
        "discarded_claims": rejected_claims,
        "issue_read_missed": any(
            item["name"] == "get_issue" and not item["ok"] for item in outcomes
        ),
        "document_read_missed": any(
            item["name"] == "read_document_excerpt" and not item["ok"] for item in outcomes
        ),
    }
