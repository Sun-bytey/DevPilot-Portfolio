import asyncio
import json
from dataclasses import replace
from typing import Any

from langgraph.runtime import Runtime

from devpilot.agent.compact import compact_report, excerpt
from devpilot.agent.context import RunExecutionContext
from devpilot.agent.specialists import execute_specialist
from devpilot.agent.state import DelegationPlan, DraftPreparation, GraphState, SpecialistTask
from devpilot.agent.tools.registry import invoke
from devpilot.agent.validators import validate_analysis
from devpilot.errors import AppError
from devpilot.llm.client import ModelError
from devpilot.llm.schemas import ChatMessage, ChatResult, ToolCall
from devpilot.mcp import client
from devpilot.runs.schemas import AnalysisResult, IssueDraft


async def delegate(state: GraphState, runtime: Runtime[RunExecutionContext]) -> dict[str, Any]:
    from devpilot.agent.graph import PROMPTS

    context = runtime.context
    await context.charge("steps")
    reply = await context.model(
        [
            ChatMessage(
                role="system", content=(PROMPTS / "multi_coordinator.v2.md").read_text("utf-8")
            ),
            ChatMessage(
                role="user",
                content=json.dumps(
                    {"task": state["question"], "intent": state["plan"]}, ensure_ascii=False
                ),
            ),
        ],
        DelegationPlan,
        "multi_delegate",
        "multi_coordinator.v2",
    )
    plan = DelegationPlan.model_validate(reply.structured)
    if state["plan"]["task_type"] == "draft_issue":
        tasks = {task.role: task.task for task in plan.tasks}
        goal = state["plan"]["normalized_question"][:600]
        plan = DelegationPlan(
            tasks=[
                SpecialistTask(
                    role="research",
                    task=tasks.get(
                        "research", f"检索并整理拟工单所需的有据事实和缺口。任务：{goal}"
                    ),
                ),
                SpecialistTask(
                    role="analysis",
                    task=tasks.get(
                        "analysis", f"核对研究证据，区分事实、假设和待执行检查。任务：{goal}"
                    ),
                    depends_on=["research"],
                ),
            ]
        )
    await context.event("delegated", plan.model_dump(mode="json"))
    return {"delegation": plan.model_dump(mode="json")}


async def specialists(state: GraphState, runtime: Runtime[RunExecutionContext]) -> dict[str, Any]:
    context = runtime.context
    plan = DelegationPlan.model_validate(state["delegation"])
    results: dict[str, Any] = {}
    result_guard = asyncio.Lock()
    async with client.connect(context) as peer:
        remaining = list(plan.tasks)
        while remaining:
            ready = [task for task in remaining if all(role in results for role in task.depends_on)]
            jobs = [
                asyncio.create_task(
                    execute_specialist(
                        replace(context, specialist_role=task.role, mcp_peer=peer),
                        task,
                        {role: results[role] for role in task.depends_on},
                        result_guard,
                    )
                )
                for task in ready
            ]
            try:
                values = await asyncio.gather(*jobs)
            finally:
                for job in jobs:
                    if not job.done():
                        job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
            for task, value in zip(ready, values, strict=True):
                results[task.role] = value
                remaining.remove(task)
    warnings = [
        f"{role}:{value['error']}" for role, value in results.items() if value["status"] == "failed"
    ]
    return {"specialists": results, "warnings": warnings}


def should_prepare_draft(state: GraphState) -> bool:
    answer = state["analysis_result"]
    return bool(
        state["plan"]["task_type"] == "draft_issue"
        and not state["plan"].get("missing_required_fields")
        and answer
        and not answer.get("issue_draft")
        and answer.get("citations")
        and (answer.get("observed_facts") or answer.get("conflicts"))
    )


async def draft(state: GraphState, runtime: Runtime[RunExecutionContext]) -> dict[str, Any]:
    from devpilot.agent.graph import PROMPTS

    context = runtime.context
    await context.charge("steps")
    answer = AnalysisResult.model_validate(state["analysis_result"])
    prompt = "multi_draft.v4"
    instructions = ChatMessage(
        role="system", content=(PROMPTS / (prompt + ".md")).read_text("utf-8")
    )
    follow_ups = state["plan"].get("verification_follow_ups", [])

    def draft_payload(compact: bool) -> dict[str, Any]:
        report = answer.model_dump(mode="json")
        if compact:
            report = compact_report(report)
            if "summary" in report:
                report["summary"] = excerpt(report["summary"], 240)
            for key in ("observed_facts", "hypotheses", "contradictions", "conflicts"):
                if key in report:
                    report[key] = report[key][:2]
            for key in ("recommended_checks", "missing_information", "gaps"):
                if key in report:
                    report[key] = report[key][:4]
        else:
            report = compact_report(report)
        return {
            "task": state["question"],
            "intent": {
                "task_type": state["plan"]["task_type"],
                "product_version": context.manifest["product_version"],
                **({"verification_follow_ups": follow_ups} if follow_ups else {}),
            },
            "analysis": report,
        }

    payload = draft_payload(False)
    draft_limit = 1200
    messages = [
        instructions,
        ChatMessage(
            role="user",
            content=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        ),
    ]
    remaining = int(await context.remaining_budget("tokens"))
    effective_messages = (
        context.with_context(messages) if context.conversation_context else messages
    )
    bound = context.chat.request_token_bound(
        effective_messages, response_model=DraftPreparation, max_tokens=draft_limit
    )
    if bound + 128 > remaining:
        payload = draft_payload(True)
        messages[1] = ChatMessage(
            role="user",
            content=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        )
        effective_messages = (
            context.with_context(messages) if context.conversation_context else messages
        )
        bound = context.chat.request_token_bound(
            effective_messages, response_model=DraftPreparation, max_tokens=draft_limit
        )
        if bound + 128 > remaining:
            draft_limit = max(900, draft_limit - (bound + 128 - remaining))
        await context.event(
            "draft.budget_compacted",
            {
                "remaining": remaining,
                "bound": bound,
                "max_output_tokens": draft_limit,
                "analysis_compact": True,
            },
        )

    async def call_draft(review: bool) -> ChatResult:
        current = payload
        for attempt in range(2):
            try:
                return await context.model(
                    [
                        instructions,
                        ChatMessage(
                            role="user",
                            content=json.dumps(current, ensure_ascii=False, separators=(",", ":")),
                        ),
                    ],
                    DraftPreparation,
                    "multi_draft",
                    prompt,
                    retry=not review,
                    max_output_tokens=draft_limit,
                )
            except ModelError as error:
                if error.code != "MODEL_SCHEMA_INVALID" or attempt:
                    raise
                diagnostic = {
                    "reason": error.details["reason"],
                    "issues": error.details.get("issues", []),
                }
                await context.event("draft.schema_invalid", {"attempt": attempt + 1, **diagnostic})
                current = {**current, "schema_feedback": diagnostic}
        raise AssertionError("Unreachable draft repair state")

    for review in (False, True):
        try:
            reply = await call_draft(review)
        except AppError as error:
            if not review or error.code not in {
                "AGENT_BUDGET_EXCEEDED",
                "MODEL_SCHEMA_INVALID",
            }:
                raise
            await context.event("draft.preparation_review_skipped", {"reason": error.code})
            break
        preparation = DraftPreparation.model_validate(reply.structured)
        if review:
            await context.event("draft.preparation_reviewed", {"status": preparation.status})
            break
        if preparation.status == "ready":
            break
        payload["review_blocking_fields"] = [
            excerpt(field, 144) for field in preparation.missing_required_fields
        ]
    if preparation.status == "needs_information":
        answer.status = "insufficient_evidence"
        answer.summary = preparation.summary
        answer.missing_information = list(
            dict.fromkeys(
                [
                    *preparation.missing_required_fields,
                    *answer.missing_information,
                ]
            )
        )[:10]
        return {"analysis_result": answer.model_dump(mode="json")}
    assert preparation.candidate is not None
    value = preparation.candidate
    if not set(value.evidence_ids) <= set(answer.citations):
        raise AppError("INVALID_CITATION", "草稿只能引用已合并核验的来源。")
    result = await invoke(
        context,
        ToolCall(
            id="multi:parent:draft", name="propose_issue", arguments=value.model_dump(mode="json")
        ),
    )
    if not result.ok:
        raise AppError("INVALID_DRAFT", "多Agent草稿未通过现有业务校验。")
    answer.issue_draft = IssueDraft.model_validate(result.data["candidate"])
    answer.status = "answered"
    answer.summary = preparation.summary
    answer.citations = list(dict.fromkeys([*answer.citations, *answer.issue_draft.evidence_ids]))
    validate_analysis(answer, set(answer.citations), allow_draft=True)
    return {"analysis_result": answer.model_dump(mode="json")}
