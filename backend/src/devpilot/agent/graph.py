import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import UUID

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, StateSnapshot, interrupt
from sqlalchemy import select

from devpilot.agent.budget import limits
from devpilot.agent.checkpoints import saver
from devpilot.agent.compact import compact_report, excerpt
from devpilot.agent.context import RunExecutionContext
from devpilot.agent.state import AgentAnalysis, GraphState, IntentPlan, MultiIntentPlan
from devpilot.agent.tools.registry import definitions, invoke
from devpilot.agent.validators import validate_analysis
from devpilot.config import Settings
from devpilot.errors import AppError
from devpilot.llm.client import ModelError
from devpilot.llm.schemas import ChatMessage, ToolCall
from devpilot.runs.models import Evidence
from devpilot.runs.schemas import AnalysisResult
from devpilot.spaces.models import Role

PROMPTS = Path(__file__).with_name("prompts")
PROMPT_NAMES = ["planner.v1", "coordinator.v2", "single_analysis.v2", "single_repair.v2"]


def single_snapshot(settings: Settings) -> dict[str, Any]:
    return {
        "pipeline_version": "single-agent-v6",
        "graph_version": "single-agent-v6",
        "tool_transport": "stdio-mcp-v1",
        "approval_version": "issue-approval-v1",
        "prompt_hashes": {
            name: hashlib.sha256((PROMPTS / (name + ".md")).read_bytes()).hexdigest()
            for name in PROMPT_NAMES
        },
        "llm_model": settings.llm_model,
        "embedding_profile": settings.embedding_profile,
        "budget": limits(settings),
        "tool_registry_version": "read-and-propose-v1",
        "tool_retrieval_mode": "hybrid",
    }


def multi_snapshot(settings: Settings) -> dict[str, Any]:
    snapshot = single_snapshot(settings)
    snapshot.update(
        pipeline_version="multi-agent-v15",
        graph_version="multi-agent-v15",
        specialist_protocol="bounded-specialists-v8",
    )
    snapshot["prompt_hashes"].pop("planner.v1")
    snapshot["prompt_hashes"] = {
        **snapshot["prompt_hashes"],
        **{
            name: hashlib.sha256((PROMPTS / (name + ".md")).read_bytes()).hexdigest()
            for name in (
                "multi_planner.v4",
                "multi_coordinator.v2",
                "research.v1",
                "research_decide.v1",
                "specialist_decide.v4",
                "specialist_analysis.v3",
                "multi_merge.v4",
                "multi_draft.v4",
            )
        },
    }
    return snapshot


VERIFICATION_DETAIL_MARKERS = (
    "具体接口",
    "接口路径",
    "接口地址",
    "提交路径",
    "请求路径",
    "端点",
    "统计口径",
    "查询位置",
    "记录数统计",
    "规范化载荷",
    "载荷字段",
    "比较字段",
    "文档标题",
    "条目位置",
    "可见资料",
    "可见证据",
    "工单编号",
    "证据出处",
    "所属服务",
    "服务或接口",
    "接口或服务",
    "接口未定",
)

SINGLE_DEFERRED_DETAIL_MARKERS = (
    "接口地址",
    "接口路径",
    "提交路径",
    "请求路径",
    "提交端点",
    "端点",
    "规范化载荷",
    "载荷字段",
    "载荷模板",
    "载荷结构",
    "回执字段",
    "记录数口径",
    "记录数统计",
    "统计口径",
    "数据来源",
    "采集方式",
    "查询位置",
    "查询方式",
    "数据清理",
    "环境准备",
    "测试环境",
    "工单创建目标位置",
    "目标位置/项目",
    "工单落地",
)


def is_deferred_verification_detail(kind: str, detail: str, research_targets: list[str]) -> bool:
    """Treat execution-specific lookup details as follow-ups when research is possible."""
    if not research_targets or kind not in {
        "missing_subject",
        "missing_behavior",
        "missing_scope",
    }:
        return False
    return any(marker in detail for marker in VERIFICATION_DETAIL_MARKERS)


def split_single_missing_fields(
    task_type: str, missing_fields: list[str]
) -> tuple[list[str], list[str]]:
    if task_type != "draft_issue":
        return missing_fields, []
    blocking, deferred = [], []
    for detail in missing_fields:
        if any(marker in detail for marker in SINGLE_DEFERRED_DETAIL_MARKERS):
            deferred.append(detail)
        else:
            blocking.append(detail)
    return blocking, deferred


async def plan(state: GraphState, runtime: Runtime[RunExecutionContext]) -> dict[str, Any]:
    context = runtime.context
    actor = await context.authorize()
    multi = state.get("agent_mode") == "multi"
    prompt = "multi_planner.v4" if multi else "planner.v1"
    schema = MultiIntentPlan if multi else IntentPlan
    messages = [
        ChatMessage(role="system", content=(PROMPTS / (prompt + ".md")).read_text("utf-8")),
        ChatMessage(
            role="user",
            content=json.dumps(
                {
                    "task": state["question"],
                    "trusted_product_version": context.manifest["product_version"],
                    "role": actor.role.value,
                },
                ensure_ascii=False,
            ),
        ),
    ]
    for attempt in range(2 if multi else 1):
        try:
            reply = await context.model(messages, schema, "agent_plan", prompt, retry=attempt == 0)
        except ModelError as error:
            if not multi or error.code != "MODEL_SCHEMA_INVALID":
                raise
            diagnostic = {
                "attempt": attempt + 1,
                "reason": error.details["reason"],
                "issues": error.details.get("issues", []),
            }
            await context.event("planner.schema_invalid", diagnostic)
            if attempt:
                raise
            messages.insert(
                1,
                ChatMessage(
                    role="system",
                    content="上一份规划未通过校验。根据原任务和契约重新生成完整 JSON。校验信息："
                    + json.dumps(diagnostic, ensure_ascii=False),
                ),
            )
        else:
            break
    intent = schema.model_validate(reply.structured)
    if intent.product_version != context.manifest["product_version"]:
        raise AppError("VERSION_SCOPE_MISMATCH", "规划结果与本次固定业务版本不符。")
    if intent.task_type == "draft_issue" and actor.role == Role.VIEWER:
        raise AppError("PERMISSION_DENIED", "只读成员不能拟定工单。", status_code=403)
    planned = {"task_type": intent.task_type, "plan": intent.plan}
    plan_data = intent.model_dump(mode="json")
    if isinstance(intent, MultiIntentPlan):
        missing_required_fields = []
        verification_follow_ups = []
        evidence_targets = [gap.detail for gap in intent.gaps if gap.kind == "searchable_evidence"]
        research_targets = list(dict.fromkeys([*evidence_targets, *intent.research_targets]))[:6]
        deferred_details = []
        for gap in intent.gaps:
            if gap.kind == "searchable_evidence":
                continue
            if intent.task_type == "draft_issue" and gap.kind in {
                "execution_setup",
                "execution_observation",
                "verification_detail",
            }:
                verification_follow_ups.append(gap.detail)
            elif intent.task_type == "draft_issue" and is_deferred_verification_detail(
                gap.kind, gap.detail, research_targets
            ):
                verification_follow_ups.append(gap.detail)
                deferred_details.append({"kind": gap.kind, "detail": gap.detail})
            else:
                missing_required_fields.append(gap.detail)
        plan_data.pop("gaps")
        plan_data.update(
            missing_required_fields=missing_required_fields,
            verification_follow_ups=verification_follow_ups,
            research_targets=research_targets,
        )
        planned.update(
            research_targets=research_targets,
            missing_required_fields=missing_required_fields,
            verification_follow_ups=verification_follow_ups,
        )
        if deferred_details:
            await context.event("planner.verification_detail_deferred", {"gaps": deferred_details})
    else:
        missing_required_fields, verification_follow_ups = split_single_missing_fields(
            intent.task_type, intent.missing_required_fields
        )
        plan_data.update(
            missing_required_fields=missing_required_fields,
            verification_follow_ups=verification_follow_ups,
        )
        planned.update(
            missing_required_fields=missing_required_fields,
            verification_follow_ups=verification_follow_ups,
        )
        if verification_follow_ups:
            await context.event(
                "planner.verification_detail_deferred",
                {"details": verification_follow_ups},
            )
    await context.event("planned", planned)
    result = None
    if missing_required_fields:
        result = AnalysisResult(
            status="insufficient_evidence",
            summary="请补充任务所需的信息后重新提问。",
            missing_information=missing_required_fields,
        ).model_dump(mode="json")
    return {
        "plan": plan_data,
        "analysis_result": result,
        "messages": [
            ChatMessage(
                role="system", content=(PROMPTS / "coordinator.v2.md").read_text("utf-8")
            ).model_dump(mode="json"),
            ChatMessage(
                role="user",
                content=json.dumps(
                    {
                        "task": state["question"],
                        "plan": plan_data,
                        "product_version": context.manifest["product_version"],
                    },
                    ensure_ascii=False,
                ),
            ).model_dump(mode="json"),
        ],
    }


def decision_messages(state: GraphState) -> list[ChatMessage]:
    messages = state["messages"]
    starts = [index for index, item in enumerate(messages) if item.get("tool_calls")]
    if not starts:
        return [ChatMessage.model_validate(item) for item in messages]
    tail = messages[starts[-1] :]
    current = {item["id"] for item in tail[0]["tool_calls"]}
    previous = [item for item in state["observations"] if item["call_id"] not in current][-6:]
    summaries = []
    for item in previous:
        result = item["result"]
        data = result["data"]
        summary = {
            "name": item["name"],
            "ok": result["ok"],
            "evidence_ids": result["evidence_ids"],
            "truncated": True,
            "hits": [
                {
                    "evidence_id": hit["evidence_id"],
                    "title": hit["title"],
                    "excerpt": hit["excerpt"][:300],
                }
                for hit in data.get("hits", [])[:4]
            ],
            "issues": data.get("issues", [])[:3],
            "snapshot_preview": data.get("snapshot", "")[:600],
        }
        if "candidate" in data:
            summary["candidate"] = data["candidate"]
        summaries.append(summary)
    context = ChatMessage(
        role="user",
        content=json.dumps({"previous_tool_observations": summaries}, ensure_ascii=False),
    )
    return [
        *[ChatMessage.model_validate(item) for item in messages[:2]],
        context,
        *[ChatMessage.model_validate(item) for item in tail],
    ]


async def decide(state: GraphState, runtime: Runtime[RunExecutionContext]) -> dict[str, Any]:
    context = runtime.context
    actor = await context.authorize()
    await context.charge("steps")
    reply = await context.model(
        decision_messages(state),
        None,
        "agent_decide",
        "coordinator.v2",
        definitions(actor.role),
    )
    calls = [item.model_dump(mode="json") for item in reply.tool_calls]
    if len(calls) > 12 or len({item["id"] for item in calls}) != len(calls):
        raise AppError("INVALID_TOOL_CALL", "模型返回过量或重复的工具调用。")
    await context.event("decision", {"step": state["step_count"] + 1, "tool_count": len(calls)})
    message = ChatMessage(
        role="assistant",
        content=reply.content,
        tool_calls=reply.tool_calls,
        reasoning_content=reply.reasoning_content,
    ).model_dump(mode="json")
    return {
        "step_count": state["step_count"] + 1,
        "pending_tools": calls,
        "messages": [*state["messages"], message],
    }


async def tools(state: GraphState, runtime: Runtime[RunExecutionContext]) -> dict[str, Any]:
    from devpilot.mcp.client import connect

    messages, observations = list(state["messages"]), list(state["observations"])
    async with connect(runtime.context) as peer:
        runtime.context.mcp_peer = peer
        try:
            for raw in state["pending_tools"]:
                call = ToolCall.model_validate(raw)
                result = await invoke(runtime.context, call)
                value = result.model_dump(mode="json")
                observations.append({"name": call.name, "call_id": call.id, "result": value})
                messages.append(
                    ChatMessage(
                        role="tool",
                        tool_call_id=call.id,
                        content=json.dumps(value, ensure_ascii=False),
                    ).model_dump(mode="json")
                )
        finally:
            runtime.context.mcp_peer = None
    return {"messages": messages, "observations": observations, "pending_tools": []}


async def analyze(state: GraphState, runtime: Runtime[RunExecutionContext]) -> dict[str, Any]:
    context = runtime.context
    multi = bool(state.get("specialists"))
    successful = {
        role: value["result"]
        for role, value in state.get("specialists", {}).items()
        if value["status"] == "succeeded"
    }
    labels = {label for value in successful.values() for label in value["evidence_ids"]}
    partial_gaps = [
        f"待核实：{detail}" for detail in state["plan"].get("verification_follow_ups", [])
    ]
    partial_gaps.extend(
        ("资料研究" if role == "research" else "证据分析") + "子任务未完成，相关结论需要补充核验。"
        for role, value in state.get("specialists", {}).items()
        if value["status"] == "failed"
    )
    partial_gaps.extend(
        ("资料研究" if role == "research" else "证据分析")
        + "子任务有原文未能读取，相关内容需要补充核验。"
        for role, value in state.get("specialists", {}).items()
        if value.get("document_read_missed")
    )
    partial_gaps.extend(
        ("资料研究" if role == "research" else "证据分析")
        + "子任务有异常工具批次未执行，结论限于已核验证据。"
        for role, value in state.get("specialists", {}).items()
        if value.get("tool_batch_skipped")
    )
    partial_gaps.extend(
        ("资料研究" if role == "research" else "证据分析")
        + "子任务有工单未能读取，相关内容需要补充核验。"
        for role, value in state.get("specialists", {}).items()
        if value.get("issue_read_missed")
    )
    if state.get("specialists", {}).get("analysis", {}).get("discarded_claims"):
        partial_gaps.append("证据分析子任务引用范围外的陈述已剔除，相关结论需要补充核验。")
    await context.authorize()
    async with context.factory() as session:
        evidence = list(
            await session.scalars(select(Evidence).where(Evidence.run_id == context.run_id))
        )
    if multi:
        evidence = [item for item in evidence if item.label in labels]
    if not evidence:
        return {
            "analysis_result": AnalysisResult(
                status="insufficient_evidence",
                summary="没有获得可核验的资料或工单证据，无法给出项目事实。",
                missing_information=[
                    "需要相关资料或可访问工单，可在补充后发起新任务。",
                    *partial_gaps,
                ][:10],
            ).model_dump(mode="json")
        }
    candidates = [
        item["result"]["data"]["candidate"]
        for item in state["observations"]
        if item["name"] == "propose_issue" and item["result"]["ok"]
    ]
    candidate = candidates[-1] if candidates else None

    def merge_payload(compact_merge: bool) -> dict[str, Any]:
        preview = [
            excerpt(item.excerpt, 180 if compact_merge else 360) if multi else item.excerpt[:2400]
            for item in evidence
        ]
        payload = {
            "task": state["question"],
            "intent": state["plan"],
            "sources": [
                {
                    "evidence_id": item.label,
                    "kind": item.kind,
                    "excerpt": snippet,
                    **({"truncated": snippet != item.excerpt} if multi else {}),
                    "revision": item.source_revision,
                    "locator": item.locator,
                }
                for item, snippet in zip(evidence, preview, strict=True)
            ],
            "validated_candidate": {
                "title": candidate["title"],
                "evidence_ids": candidate["evidence_ids"],
            }
            if candidate
            else None,
            "validation_errors": state["warnings"],
            "product_version": context.manifest["product_version"],
        }
        if multi:
            payload.pop("validated_candidate")
            payload["intent"] = {"task_type": state["plan"]["task_type"]}
            payload["specialists"] = {
                role: {"evidence_ids": value["evidence_ids"]}
                if compact_merge
                else compact_report(value)
                for role, value in successful.items()
            }
            payload["coverage_gaps"] = partial_gaps
            if feedback := state.get("merge_schema_feedback"):
                payload["schema_feedback"] = feedback
        return payload

    compact_merge = multi and bool(state["repair_count"])
    payload = merge_payload(compact_merge)
    prompt = "single_repair.v2" if state["repair_count"] else "single_analysis.v2"
    if multi:
        prompt = "multi_merge.v4"
    messages = [
        ChatMessage(role="system", content=(PROMPTS / (prompt + ".md")).read_text("utf-8")),
        ChatMessage(
            role="user",
            content=json.dumps(
                payload, ensure_ascii=False, separators=(",", ":") if multi else None
            ),
        ),
    ]
    merge_limit = 1600
    merge_tokens: int | None = None
    budget_compacted = False
    if multi:
        effective_messages = (
            context.with_context(messages) if context.conversation_context else messages
        )
        remaining = int(await context.remaining_budget("tokens"))
        bound = context.chat.request_token_bound(
            effective_messages, response_model=AgentAnalysis, max_tokens=merge_limit
        )
        if bound + 128 > remaining and not compact_merge:
            compact_merge = True
            budget_compacted = True
            payload = merge_payload(True)
            messages[1] = ChatMessage(
                role="user",
                content=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            )
            effective_messages = (
                context.with_context(messages) if context.conversation_context else messages
            )
            bound = context.chat.request_token_bound(
                effective_messages, response_model=AgentAnalysis, max_tokens=merge_limit
            )
        if bound + 128 > remaining:
            merge_limit = max(900, merge_limit - (bound + 128 - remaining))
            budget_compacted = True
        merge_tokens = merge_limit
        if budget_compacted:
            await context.event(
                "merge.budget_compacted",
                {
                    "remaining": remaining,
                    "bound": bound,
                    "max_output_tokens": merge_limit,
                    "specialists_compact": compact_merge,
                },
            )
    try:
        reply = await context.model(
            messages,
            AgentAnalysis,
            "agent_answer",
            prompt,
            max_output_tokens=merge_tokens,
        )
        generated = AgentAnalysis.model_validate(reply.structured)
        answer = AnalysisResult.model_validate(
            {**generated.model_dump(mode="json"), "issue_draft": candidate}
        )
        validate_analysis(answer, {item.label for item in evidence}, allow_draft=True)
        if (
            state["plan"]["task_type"] == "draft_issue"
            and not multi
            and answer.status == "answered"
            and not answer.issue_draft
        ):
            raise AppError("INVALID_DRAFT", "拟定工单任务没有提供经工具校验的候选。")
    except AppError as error:
        diagnostic = {}
        if multi and isinstance(error, ModelError) and error.code == "MODEL_SCHEMA_INVALID":
            diagnostic = {
                "reason": error.details["reason"],
                "issues": error.details.get("issues", []),
            }
            await context.event(
                "merge.schema_invalid", {"attempt": state["repair_count"] + 1, **diagnostic}
            )
        if state["repair_count"] or error.code not in {
            "INVALID_CITATION",
            "INVALID_DRAFT",
            "UNSUPPORTED_ANSWER",
            "MODEL_SCHEMA_INVALID",
        }:
            raise
        await context.event("repairing", {"attempt": 1, "reason": error.code})
        return {
            "repair_count": 1,
            "analysis_result": None,
            "warnings": [*state["warnings"], error.code],
            **({"merge_schema_feedback": diagnostic} if diagnostic else {}),
        }
    if multi:
        answer.missing_information = list(
            dict.fromkeys(
                [
                    *partial_gaps,
                    *answer.missing_information,
                    *[gap for value in successful.values() for gap in value["gaps"]],
                ]
            )
        )[:10]
    await context.authorize()
    return {"analysis_result": answer.model_dump(mode="json")}


async def save_draft(state: GraphState, runtime: Runtime[RunExecutionContext]) -> dict[str, Any]:
    from devpilot.runs.approvals import prepare

    group = await prepare(runtime.context, AnalysisResult.model_validate(state["analysis_result"]))
    return {"approval_group_id": group}


async def remember(state: GraphState, runtime: Runtime[RunExecutionContext]) -> dict[str, Any]:
    from devpilot.memory.summarization import propose

    await propose(runtime.context, state["question"])
    return {}


def wait_approval(state: GraphState) -> dict[str, Any]:
    # This node has no pre-interrupt business side effects; resuming re-enters it.
    interrupt({"approval_group_id": state["approval_group_id"]})
    return {}


async def create_issue(state: GraphState, runtime: Runtime[RunExecutionContext]) -> dict[str, Any]:
    from devpilot.mcp.client import connect

    assert state["approval_group_id"] is not None
    async with connect(runtime.context, write=True) as peer:
        await peer.create_approved_issue()
    return {}


def build_graph(
    checkpointer: AsyncPostgresSaver,
    mode: str = "single",
) -> CompiledStateGraph[GraphState, RunExecutionContext, GraphState, GraphState]:
    builder = StateGraph(GraphState, context_schema=RunExecutionContext)
    builder.add_node("plan", plan)
    builder.add_node("decide", decide)
    builder.add_node("tools", tools)
    builder.add_node("analyze", analyze)
    builder.add_node("remember", remember)
    builder.add_node("save_draft", save_draft)
    builder.add_node("wait_approval", wait_approval)
    builder.add_node("create_issue", create_issue)
    if mode == "multi":
        from devpilot.agent.coordinator import delegate, draft, should_prepare_draft, specialists

        builder.add_node("delegate", delegate)
        builder.add_node("specialists", specialists)
        builder.add_node("draft", draft)
        builder.add_conditional_edges(
            "delegate",
            lambda state: "specialists" if state["delegation"]["tasks"] else "decide",
            {"specialists": "specialists", "decide": "decide"},
        )
        builder.add_edge("specialists", "analyze")
        builder.add_edge("draft", "remember")
    builder.add_edge(START, "plan")
    builder.add_conditional_edges(
        "plan",
        lambda state: "done" if state["analysis_result"] else "continue",
        {"done": "remember", "continue": "delegate" if mode == "multi" else "decide"},
    )
    builder.add_conditional_edges(
        "decide",
        lambda state: "tools" if state["pending_tools"] else "analyze",
        {"tools": "tools", "analyze": "analyze"},
    )
    builder.add_conditional_edges(
        "tools",
        lambda state: (
            "analyze"
            if any(
                item["name"] == "propose_issue" and item["result"]["ok"]
                for item in state["observations"]
            )
            else "decide"
        ),
        {"analyze": "analyze", "decide": "decide"},
    )
    if mode == "multi":
        builder.add_conditional_edges(
            "analyze",
            lambda state: (
                "repair"
                if not state["analysis_result"]
                else "draft"
                if should_prepare_draft(state)
                else "done"
            ),
            {"repair": "analyze", "draft": "draft", "done": "remember"},
        )
    else:
        builder.add_conditional_edges(
            "analyze",
            lambda state: (
                "draft"
                if state["analysis_result"]
                and state["analysis_result"].get("issue_draft")
                and state["analysis_result"]["status"] == "answered"
                else "done"
                if state["analysis_result"]
                else "repair"
            ),
            {"done": "remember", "repair": "analyze", "draft": "remember"},
        )
    builder.add_conditional_edges(
        "remember",
        lambda state: (
            "draft"
            if state["analysis_result"] and state["analysis_result"].get("issue_draft")
            else "done"
        ),
        {"draft": "save_draft", "done": END},
    )
    builder.add_edge("save_draft", "wait_approval")
    builder.add_edge("wait_approval", "create_issue")
    builder.add_edge("create_issue", END)
    return builder.compile(checkpointer=checkpointer)


async def execute_graph(context: RunExecutionContext, question: str) -> AnalysisResult | None:
    async with saver(context.settings) as checkpointer:
        mode = context.configuration.get("agent_mode", "single")
        graph = build_graph(checkpointer, mode)
        config: RunnableConfig = {
            "configurable": {"thread_id": str(context.run_id)},
            "recursion_limit": 40,
        }
        saved = await checkpointer.aget_tuple(config)
        initial: GraphState = {
            "run_id": str(context.run_id),
            "question": question,
            "plan": {},
            "messages": [],
            "pending_tools": [],
            "observations": [],
            "analysis_result": None,
            "repair_count": 0,
            "step_count": 0,
            "warnings": [],
            "approval_group_id": None,
            "agent_mode": mode,
        }
        invocation: Any = initial
        if not saved:
            from devpilot.runs.approvals import current_approval

            async with context.factory() as session:
                if await current_approval(session, context.run_id):
                    raise AppError("CHECKPOINT_MISSING", "审批的图状态缺失，请新建任务。")
        if saved:
            from devpilot.runs.approvals import current_approval

            snapshot = await graph.aget_state(config)
            async with context.factory() as session:
                approval = await current_approval(session, context.run_id)
            paused = any(task.interrupts for task in snapshot.tasks)
            if paused:
                if (
                    approval is None
                    or approval.status != "approved"
                    or snapshot.next != ("wait_approval",)
                    or snapshot.values.get("approval_group_id") != str(approval.approval_group_id)
                ):
                    raise AppError("APPROVAL_STATE_INVALID", "中断点尚未有效批准，不能继续。")
                invocation = Command(resume={"approval_group_id": str(approval.approval_group_id)})
            elif context.configuration.get("resume_checkpoint"):
                invocation = None
            else:
                raise AppError("CHECKPOINT_ALREADY_EXISTS", "只能通过运行恢复继续已有图状态。")
        try:
            final = await graph.ainvoke(invocation, config, context=context, durability="sync")
        except TimeoutError:
            raise AppError("TIME_BUDGET_EXCEEDED", "本次任务达到活跃执行时间限制。") from None
        if final.get("__interrupt__"):
            from devpilot.runs.approvals import publish_pending

            snapshot = await graph.aget_state(config)
            group = final["approval_group_id"]
            if snapshot.next != ("wait_approval",) or not any(
                item.value == {"approval_group_id": group}
                for task in snapshot.tasks
                for item in task.interrupts
            ):
                raise AppError("CHECKPOINT_INVALID", "图等待点未持久化，暂不能批准。")
            await context.authorize()
            await publish_pending(context, group)
            return None
        if saved:
            from devpilot.runs.models import Run

            async with context.factory() as session:
                run = await session.get(Run, context.run_id)
                if run is None or run.status != "running":
                    return None
        await context.authorize()
        await context.event(
            "checkpoint_saved", {"graph_version": context.configuration["graph_version"]}
        )
        return AnalysisResult.model_validate(final["analysis_result"])


async def graph_snapshot(settings: Settings, rid: UUID) -> StateSnapshot | None:
    async with saver(settings) as checkpointer:
        config: RunnableConfig = {"configurable": {"thread_id": str(rid)}}
        saved = await checkpointer.aget_tuple(config)
        if not saved:
            return None
        mode = saved.checkpoint["channel_values"].get("agent_mode", "single")
        return await build_graph(checkpointer, mode).aget_state(config)
