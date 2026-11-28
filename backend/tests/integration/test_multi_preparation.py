import json
from uuid import UUID, uuid4

import httpx
import pytest
from backend.tests.integration.test_multi_agent import MultiFixture
from backend.tests.integration.test_rag import create_run, run_job
from backend.tests.integration.test_rag import rag as rag
from backend.tests.integration.test_single_agent import prepare
from backend.tests.integration.test_single_agent import single as single
from sqlalchemy import select

from devpilot.config import PROJECT_ROOT
from devpilot.llm.client import ChatClient, ModelError
from devpilot.llm.schemas import ChatResult, ToolCall
from devpilot.llm.usage import Usage
from devpilot.runs.models import Run

pytestmark = pytest.mark.integration


def preparation_case(stage, repeat):
    fixture = PROJECT_ROOT / "backend/tests/fixtures/multi_preparation_cases.json"
    return json.loads(fixture.read_text("utf-8"))[stage][str(repeat)]


class PhaseModel(MultiFixture):
    """Local HTTP responses reproduce truncation when a report prompt is used for decisions."""

    async def complete(self, messages, **kwargs):
        planned = await super().complete(messages, **kwargs)

        def response(request):
            payload = json.loads(request.content)
            confused = not kwargs.get("response_model") and messages[0].content.startswith(
                "# specialist_analysis.v1"
            )
            message = {"content": planned.content}
            if planned.tool_calls:
                message["tool_calls"] = [
                    {
                        "id": call.id,
                        "function": {"name": call.name, "arguments": json.dumps(call.arguments)},
                    }
                    for call in planned.tool_calls
                ]
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": message,
                            "finish_reason": "length" if confused else planned.finish_reason,
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 30,
                        "completion_tokens": payload["max_tokens"] if confused else 20,
                        "total_tokens": 30 + (payload["max_tokens"] if confused else 20),
                    },
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as http:
            wire = ChatClient(self.settings, http_client=http)
            return await wire.complete(messages, **kwargs)


class PreparationModel(MultiFixture):
    def __init__(self, settings, *, ready=True, invalid_citation=False):
        super().__init__(settings, "draft")
        self.ready = ready
        self.preparations = 0
        self.invalid_citation = invalid_citation

    async def complete(self, messages, **kwargs):
        schema = kwargs.get("response_model")
        if schema and schema.__name__ == "DraftPreparation":
            self.calls += 1
            self.preparations += 1
            analysis = json.loads(messages[-1].content)["analysis"]
            data = {
                "status": "ready" if self.ready else "needs_information",
                "summary": "已整理待人工批准的验证计划；实验尚未执行。"
                if self.ready
                else "缺少验收条件，请补充。",
                "candidate": {
                    "title": "尚未执行的幂等核验计划",
                    "description": "依据规范拟定验证计划，尚未执行或复现。",
                    "steps": ["拟两次提交相同请求键"],
                    "criteria": ["拟核对原回执和记录数"],
                    "priority": "medium",
                    "evidence_ids": ["E404"] if self.invalid_citation else analysis["citations"],
                }
                if self.ready
                else None,
                "missing_required_fields": [] if self.ready else ["验收条件"],
            }
            return ChatResult(
                content=json.dumps(data, ensure_ascii=False),
                structured=data,
                finish_reason="stop",
                usage=Usage(input_tokens=30, output_tokens=20, total_tokens=50),
            )
        reply = await super().complete(messages, **kwargs)
        if schema and schema.__name__ == "AgentAnalysis":
            payload = json.loads(messages[-1].content)
            assert "intent" in payload and "validated_candidate" not in payload
            reply.structured.update(
                status="insufficient_evidence",
                summary="已有规范事实，验证实验尚未执行。",
                missing_information=["尚无实验观测结果"],
            )
        return reply


async def test_specialist_decisions_do_not_use_structured_report_prompt(single):
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    await run_job(single, rid, model=PhaseModel(single.settings))
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "succeeded", final
    assert not [event for event in final["events"] if event["type"] == "specialist.failed"]
    assert len([event for event in final["events"] if event["type"] == "specialist.completed"]) == 2


@pytest.mark.parametrize("ready", [True, False])
async def test_analysis_gaps_and_draft_readiness_are_distinct(single, ready):
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = PreparationModel(single.settings, ready=ready)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert model.preparations == (1 if ready else 2), final
    assert final["status"] == ("waiting_approval" if ready else "succeeded"), final
    assert "尚无实验观测结果" in final["result"]["missing_information"]
    assert final["result"]["issue_receipt"] is None
    if ready:
        assert final["approval"]["status"] == "pending"
        assert final["result"]["status"] == "answered"
    else:
        assert final["approval"] is None and final["result"]["issue_draft"] is None
        assert "验收条件" in final["result"]["missing_information"]


async def test_verification_draft_rechecks_future_work_before_asking_for_input(single):
    class Recheck(PreparationModel):
        async def complete(self, messages, **kwargs):
            schema = kwargs.get("response_model")
            if schema and schema.__name__ == "DraftPreparation":
                payload = json.loads(messages[-1].content)
                review = payload.get("review_blocking_fields")
                self.ready = review is not None
                reply = await super().complete(messages, **kwargs)
                if self.ready:
                    assert review == ["缺少规范化规则", "尚无实验观测结果"]
                    assert "尚无实验观测结果" in payload["analysis"]["missing_information"]
                else:
                    reply.structured["missing_required_fields"] = [
                        "缺少规范化规则",
                        "尚无实验观测结果",
                    ]
                return reply
            return await super().complete(messages, **kwargs)

    owner, sid, _, cid = await prepare(single)
    rid = (
        await create_run(
            owner,
            cid,
            agent_mode="multi",
            input="根据可见领取规范拟一份待执行的验证工单：同键提交两次，比对回执和记录数。",
        )
    ).json()["id"]
    url = f"/api/v1/spaces/{sid}/issues"
    before = (await owner.get(url)).json()["items"]
    model = Recheck(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    assert model.preparations == 2
    assert final["approval"]["status"] == "pending"
    assert final["result"]["citations"] and final["result"]["issue_receipt"] is None
    assert "尚无实验观测结果" in final["result"]["missing_information"]
    assert any(
        event["type"] == "draft.preparation_reviewed" and event["payload"]["status"] == "ready"
        for event in final["events"]
    )
    assert len((await owner.get(url)).json()["items"]) == len(before)


async def test_ready_verification_draft_still_requires_approval_and_is_idempotent(single):
    owner, sid, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = PreparationModel(single.settings)
    before = (await owner.get(f"/api/v1/spaces/{sid}/issues")).json()["items"]
    await run_job(single, rid, model=model)
    pending = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert pending["status"] == "waiting_approval"
    assert len((await owner.get(f"/api/v1/spaces/{sid}/issues")).json()["items"]) == len(before)
    approval = pending["approval"]
    response = await owner.post(
        f"/api/v1/approvals/{approval['id']}/decision",
        json={
            "decision": "approve",
            "expected_revision": approval["draft_revision"],
            "payload_hash": approval["payload_hash"],
        },
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 200
    calls = model.calls
    await run_job(single, rid, model=model, generation=2)
    await run_job(single, rid, model=model, generation=2)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "succeeded" and final["result"]["issue_receipt"]
    assert model.calls == calls
    assert len((await owner.get(f"/api/v1/spaces/{sid}/issues")).json()["items"]) == len(before) + 1
    assert "尚无实验观测结果" in final["result"]["missing_information"]


async def test_draft_recheck_cannot_exceed_model_budget(single):
    owner, _, _, cid = await prepare(single)
    settings = single.settings.model_copy(update={"agent_max_model_requests": 10})
    single.settings = single.app.state.settings = settings
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = PreparationModel(settings, ready=False)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert model.calls == 10 and model.preparations == 1
    assert final["status"] == "succeeded" and final["result"]["status"] == "insufficient_evidence"
    assert final["approval"] is None and final["result"]["issue_draft"] is None
    assert "验收条件" in final["result"]["missing_information"]
    assert any(event["type"] == "draft.preparation_review_skipped" for event in final["events"])


async def test_partial_specialist_failure_remains_visible_in_ready_draft(single):
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = PreparationModel(single.settings)
    model.variant = "local_timeout"
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    assert any("证据分析子任务未完成" in gap for gap in final["result"]["missing_information"])
    assert [e for e in final["events"] if e["type"] == "specialist.failed"]
    assert final["result"]["issue_receipt"] is None


async def test_verbose_specialists_can_still_reach_approval_with_original_budget(single):
    class Verbose(PreparationModel):
        # R2's first failed slot used 14,646 tokens through the second specialist result.
        usage_before_merge = (912, 1146, 1340, 2144, 2069, 1757, 2234, 3044)

        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            if self.calls <= len(self.usage_before_merge):
                total = self.usage_before_merge[self.calls - 1]
                reply.usage = Usage(input_tokens=total - 20, output_tokens=20, total_tokens=total)
            schema = kwargs.get("response_model")
            if schema and schema.__name__ in {"ResearchResult", "SpecialistAnalysis"}:
                label = reply.structured["evidence_ids"][0]
                claim = {"text": "可见规范与适用条件。" * 36, "evidence_ids": [label]}
                reply.structured.update(facts=[claim] * 3, gaps=["待补核验条件。" * 28] * 4)
                if schema.__name__ == "SpecialistAnalysis":
                    reply.structured.update(
                        hypotheses=[{**claim, "verification": "核对回执与记录数。" * 30}] * 2,
                        contradictions=[claim] * 2,
                        checks=["待执行验证步骤。" * 28] * 4,
                    )
            return reply

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = Verbose(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    assert model.preparations == 1 and {"research", "analysis"} <= model.results
    assert final["usage_totals"]["tokens"] < final["config_snapshot"]["budget"]["tokens"] == 30000
    assert final["result"]["citations"] and final["result"]["issue_receipt"] is None


@pytest.mark.parametrize(
    "reason,invalid_result",
    [("too_many_calls", False), ("duplicate_ids", False), ("too_many_calls", True)],
)
async def test_malformed_analysis_batch_keeps_inherited_evidence_without_executing_it(
    single, reason, invalid_result
):
    class BadBatch(PreparationModel):
        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            if not kwargs.get("response_model") and messages[0].content.startswith(
                "# specialist_decide.v"
            ):
                call = ToolCall(
                    id="bad-batch", name="search_knowledge", arguments={"query": "领取"}
                )
                reply.tool_calls = (
                    [call.model_copy(update={"id": f"bad-batch-{n}"}) for n in range(3)]
                    if reason == "too_many_calls"
                    else [call, call.model_copy(update={"arguments": {"query": "另一请求"}})]
                )
                reply.finish_reason = "tool_calls"
            elif (
                invalid_result
                and getattr(kwargs.get("response_model"), "__name__", "") == "SpecialistAnalysis"
            ):
                reply.structured["facts"][0]["evidence_ids"] = ["E404"]
            return reply

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = BadBatch(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    events = final["events"]
    expected_event = "specialist.failed" if invalid_result else "specialist.completed"
    assert any(
        e["type"] == expected_event and e["payload"]["specialist"] == "analysis" for e in events
    )
    skipped = next(e for e in events if e["type"] == "specialist.tool_batch_skipped")
    assert skipped["payload"]["reason"] == reason
    assert not any("bad-batch" in item["call_id"] for item in final["tool_observations"])
    assert any("工具批次未执行" in gap for gap in final["result"]["missing_information"])
    if invalid_result:
        assert "E404" not in final["result"]["citations"]
        assert any(
            "引用范围外的陈述已剔除" in gap for gap in final["result"]["missing_information"]
        )


async def test_analysis_reselects_over_limit_batch_within_existing_two_turns(single):
    class OverLimitOnce(PreparationModel):
        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            if not kwargs.get("response_model") and messages[0].content.startswith(
                "# specialist_decide.v"
            ):
                if self.role_steps["analysis"] == 1:
                    reply.tool_calls = [
                        ToolCall(
                            id=f"over-limit-{index}",
                            name="search_knowledge",
                            arguments={"query": "领取"},
                        )
                        for index in range(3)
                    ]
                else:
                    feedback = json.loads(messages[-1].content)
                    assert feedback["tool_batch_rejected"] == "too_many_calls"
                    assert feedback["tool_batch_limit"] == 2
                    assert feedback["dependencies"]["research"]["result"]["evidence_ids"]
                    assert [message.role for message in messages if message.role != "system"] == [
                        "user"
                    ]
                    assert not any(message.tool_calls for message in messages)
                    reply.tool_calls = [
                        ToolCall(
                            id="reselected",
                            name="search_knowledge",
                            arguments={"query": "领取"},
                        )
                    ]
                reply.finish_reason = "tool_calls"
            return reply

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = OverLimitOnce(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    assert model.role_steps["analysis"] == 2
    traces = [item["call_id"] for item in final["tool_observations"]]
    assert not any("over-limit-" in call_id for call_id in traces)
    assert sum("reselected" in call_id for call_id in traces) == 1
    assert not any(e["type"] == "specialist.tool_batch_skipped" for e in final["events"])
    rejected = next(e for e in final["events"] if e["type"] == "specialist.tool_batch_rejected")
    assert rejected["payload"]["reason"] == "too_many_calls"
    assert not any("工具批次未执行" in gap for gap in final["result"]["missing_information"])


async def test_research_reselects_over_limit_batch_after_one_tool_round(single):
    class OverLimitAfterRound(PreparationModel):
        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            if not kwargs.get("response_model") and messages[0].content.startswith(
                "# research_decide.v"
            ):
                step = self.role_steps["research"]
                if step == 1:
                    assert json.loads(messages[-1].content)["tool_batch_limit"] == 2
                    reply.tool_calls = [
                        ToolCall(
                            id=f"research-first-{index}",
                            name="search_knowledge",
                            arguments={"query": "领取", "top_k": 1},
                        )
                        for index in range(2)
                    ]
                elif step == 2:
                    reply.tool_calls = [
                        ToolCall(
                            id=f"research-over-limit-{index}",
                            name="search_knowledge",
                            arguments={"query": "领取", "top_k": 1},
                        )
                        for index in range(3)
                    ]
                else:
                    feedback = json.loads(messages[-1].content)
                    assert feedback["tool_batch_rejected"] == "too_many_calls"
                    assert feedback["tool_batch_limit"] == 2
                    assert any(message.role == "tool" for message in messages)
                    reply.tool_calls = [
                        ToolCall(
                            id="research-reselected",
                            name="search_knowledge",
                            arguments={"query": "领取", "top_k": 1},
                        )
                    ]
                reply.finish_reason = "tool_calls"
            return reply

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = OverLimitAfterRound(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    assert model.role_steps["research"] == 3
    traces = [item["call_id"] for item in final["tool_observations"]]
    assert not any("research-over-limit-" in call_id for call_id in traces)
    assert sum("research-first-" in call_id for call_id in traces) == 2
    assert sum("research-reselected" in call_id for call_id in traces) == 1
    assert not any(e["type"] == "specialist.tool_batch_skipped" for e in final["events"])
    rejected = next(e for e in final["events"] if e["type"] == "specialist.tool_batch_rejected")
    assert rejected["payload"]["reason"] == "too_many_calls"
    assert not any("工具批次未执行" in gap for gap in final["result"]["missing_information"])


@pytest.mark.parametrize(
    "roles", [[], ["research"], ["analysis"]], ids=["empty", "research", "analysis"]
)
async def test_grounded_multi_draft_completes_incomplete_delegation(single, roles):
    class ShortPlan(PreparationModel):
        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            schema = kwargs.get("response_model")
            if schema and schema.__name__ == "DelegationPlan":
                reply.structured["tasks"] = [
                    dict(task, depends_on=[])
                    for task in reply.structured["tasks"]
                    if task["role"] in roles
                ]
            return reply

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    await run_job(single, rid, model=ShortPlan(single.settings))
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    sequence = [
        (event["type"], event["payload"]["specialist"])
        for event in final["events"]
        if event["type"] in {"specialist.started", "specialist.completed"}
    ]
    assert sequence == [
        ("specialist.started", "research"),
        ("specialist.completed", "research"),
        ("specialist.started", "analysis"),
        ("specialist.completed", "analysis"),
    ]
    assert final["approval"]["status"] == "pending"
    assert final["result"]["issue_receipt"] is None


async def test_draft_research_targets_are_forwarded_instead_of_blocking_planner(single):
    class EvidencePlan(PreparationModel):
        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            schema = kwargs.get("response_model")
            if schema and schema.__name__ in {"IntentPlan", "MultiIntentPlan"}:
                if "research_targets" in schema.model_fields:
                    reply.structured["research_targets"] = ["查规范中的回执约束"]
                else:
                    reply.structured["missing_required_fields"] = ["提供回执规范原文"]
            elif schema and schema.__name__ == "DelegationPlan":
                self.handoff = json.loads(messages[-1].content)["intent"]["research_targets"]
            return reply

    owner, sid, _, cid = await prepare(single)
    rid = (
        await create_run(
            owner,
            cid,
            agent_mode="multi",
            input="查本空间领取规范，拟同键重复请求并比对回执的待审验证工单。",
        )
    ).json()["id"]
    before = (await owner.get(f"/api/v1/spaces/{sid}/issues")).json()["items"]
    model = EvidencePlan(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    assert model.handoff == ["查规范中的回执约束"] and model.results == {"research", "analysis"}
    planned = next(event["payload"] for event in final["events"] if event["type"] == "planned")
    assert planned["research_targets"] == model.handoff and planned["missing_required_fields"] == []
    assert final["approval"]["status"] == "pending" and final["result"]["issue_receipt"] is None
    assert (
        final["result"]["citations"]
        and "尚无实验观测结果" in final["result"]["missing_information"]
    )
    assert len((await owner.get(f"/api/v1/spaces/{sid}/issues")).json()["items"]) == len(before)


@pytest.mark.parametrize("required_gap", [False, True], ids=["execution_only", "mixed"])
async def test_planner_defers_r6_execution_setup_without_waiving_real_gaps(single, required_gap):
    recorded = preparation_case("R6", 2)
    task = recorded["input"]
    environment_gap = recorded["gap"]
    observation_gap = "实际运行两次提交后取得的回执和记录数"
    target_gap = "需要说明要验证的故障对象和可观察症状"
    if required_gap:
        task = "帮我拟一个验证工单。以后在自建环境运行，入口和配置待确认。"

    class ExecutionPlan(PreparationModel):
        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            schema = kwargs.get("response_model")
            if schema and schema.__name__ == "MultiIntentPlan":
                details = [environment_gap, observation_gap]
                if "gaps" in schema.model_fields:
                    reply.structured["gaps"] = [
                        {"kind": "execution_setup", "detail": environment_gap},
                        {"kind": "execution_observation", "detail": observation_gap},
                    ]
                    if required_gap:
                        reply.structured["gaps"].append(
                            {"kind": "missing_subject", "detail": target_gap}
                        )
                else:
                    reply.structured["missing_required_fields"] = details + (
                        [target_gap] if required_gap else []
                    )
            elif schema and schema.__name__ == "DelegationPlan":
                self.delegated_intent = json.loads(messages[-1].content)["intent"]
            elif schema and schema.__name__ == "DraftPreparation":
                self.draft_input = json.loads(messages[-1].content)
            return reply

    owner, sid, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi", input=task)).json()["id"]
    url = f"/api/v1/spaces/{sid}/issues"
    before = (await owner.get(url)).json()["items"]
    model = ExecutionPlan(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    if required_gap:
        assert final["result"]["missing_information"] == [target_gap]
    else:
        assert final["status"] == "waiting_approval", final
    planned = next(event["payload"] for event in final["events"] if event["type"] == "planned")
    assert planned["verification_follow_ups"] == [environment_gap, observation_gap]
    assert final["result"]["issue_receipt"] is None
    assert len((await owner.get(url)).json()["items"]) == len(before)
    if required_gap:
        assert planned["missing_required_fields"] == [target_gap]
        assert final["approval"] is None and final["result"]["issue_draft"] is None
        assert model.calls == 1 and not model.started
        return
    assert planned["missing_required_fields"] == []
    assert final["approval"]["status"] == "pending"
    assert model.results == {"research", "analysis"} and final["result"]["citations"]
    assert model.delegated_intent["verification_follow_ups"] == planned["verification_follow_ups"]
    assert (
        model.draft_input["intent"]["verification_follow_ups"] == planned["verification_follow_ups"]
    )
    follow_ups = [f"待核实：{item}" for item in planned["verification_follow_ups"]]
    assert all(item in final["result"]["missing_information"] for item in follow_ups)


async def test_missing_draft_requirements_stop_before_delegation(single):
    class MissingPlan(PreparationModel):
        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            schema = kwargs.get("response_model")
            if schema and schema.__name__ in {"IntentPlan", "MultiIntentPlan"}:
                if schema.__name__ == "MultiIntentPlan":
                    reply.structured["gaps"] = [
                        {"kind": "missing_behavior", "detail": "待验证现象"}
                    ]
                    reply.structured["research_targets"] = ["检索可能相关的规范"]
                else:
                    reply.structured["missing_required_fields"] = ["待验证现象"]
            return reply

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi", input="坏了，帮我拟工单。")).json()[
        "id"
    ]
    model = MissingPlan(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "succeeded" and final["result"]["status"] == "insufficient_evidence"
    assert final["result"]["missing_information"] == ["待验证现象"]
    assert final["approval"] is None and final["result"]["issue_draft"] is None
    planned = next(event["payload"] for event in final["events"] if event["type"] == "planned")
    assert planned["missing_required_fields"] == ["待验证现象"]
    assert model.calls == 1 and not model.started


@pytest.mark.parametrize("missing_subject", [False, True], ids=["searchable", "mixed"])
async def test_planner_routes_r7_evidence_to_search_and_keeps_blockers(single, missing_subject):
    recorded = preparation_case("R7", 3)
    source_gap = recorded["gap"]
    subject_gap = "请说明发生故障的对象"

    class SourcePlan(PreparationModel):
        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            schema = kwargs.get("response_model")
            if schema and schema.__name__ == "MultiIntentPlan":
                new_prompt = messages[0].content.startswith(
                    ("# multi_planner.v3", "# multi_planner.v4")
                )
                gaps = [
                    {
                        "kind": "searchable_evidence" if new_prompt else "required_input",
                        "detail": source_gap,
                    }
                ]
                if missing_subject:
                    gaps.append(
                        {
                            "kind": "missing_subject" if new_prompt else "required_input",
                            "detail": subject_gap,
                        }
                    )
                reply.structured["gaps"] = gaps
                reply.structured["research_targets"] = ["查本空间已有的领取规范与历史工单"]
            elif schema and schema.__name__ == "DelegationPlan":
                self.targets = json.loads(messages[-1].content)["intent"]["research_targets"]
            return reply

    owner, sid, _, cid = await prepare(single)
    task = (
        "帮我拟工单，查当前空间的规范。还没有说明出问题的对象。"
        if missing_subject
        else recorded["input"]
    )
    rid = (await create_run(owner, cid, agent_mode="multi", input=task)).json()["id"]
    url = f"/api/v1/spaces/{sid}/issues"
    before = (await owner.get(url)).json()["items"]
    model = SourcePlan(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    planned = next(event["payload"] for event in final["events"] if event["type"] == "planned")
    assert planned["missing_required_fields"] == ([subject_gap] if missing_subject else [])
    assert planned["research_targets"] == [source_gap, "查本空间已有的领取规范与历史工单"]
    assert len((await owner.get(url)).json()["items"]) == len(before)
    if missing_subject:
        assert final["result"]["missing_information"] == [subject_gap]
        assert final["approval"] is None and model.calls == 1
        assert not final["tool_observations"] and not model.started
    else:
        assert model.targets == planned["research_targets"]
        assert final["status"] == "waiting_approval" and final["approval"]["status"] == "pending"
        assert final["result"]["citations"] and final["result"]["issue_receipt"] is None


@pytest.mark.parametrize("outcome", ["recovered", "still_invalid", "budget_limited"])
async def test_planner_records_safe_validation_diagnostics_and_repairs_once(single, outcome):
    class InvalidPlan(PreparationModel):
        attempts = 0

        async def complete(self, messages, **kwargs):
            schema = kwargs.get("response_model")
            if not schema or schema.__name__ != "MultiIntentPlan":
                return await super().complete(messages, **kwargs)
            self.attempts += 1
            data = {
                "task_type": "draft_issue",
                "normalized_question": "坏了，帮我拟工单。",
                "product_version": "v2.1",
                "plan": ["明确故障对象"],
                "gaps": [{"kind": "missing_subject", "detail": "待验证对象"}],
                "research_targets": [],
            }
            if self.attempts == 1 or outcome == "still_invalid":
                data["gaps"] = [{"kind": "PRIVATE-INVALID-KIND", "detail": "PRIVATE-GAP-TEXT"}]
                data["PRIVATE-EXTRA-FIELD"] = "private-value"
            else:
                assert "PRIVATE-" not in json.dumps([m.model_dump() for m in messages])
            response = httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": json.dumps(data)}, "finish_reason": "stop"}
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                },
            )
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as http:
                return await ChatClient(self.settings, http_client=http).complete(
                    messages, **kwargs
                )

    owner, _, _, cid = await prepare(single)
    settings = single.settings.model_copy(
        update={"agent_max_model_requests": 1} if outcome == "budget_limited" else {}
    )
    single.settings = single.app.state.settings = settings
    rid = (await create_run(owner, cid, agent_mode="multi", input="坏了，帮我拟工单。")).json()[
        "id"
    ]
    model = InvalidPlan(settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    diagnostics = [e["payload"] for e in final["events"] if e["type"] == "planner.schema_invalid"]
    assert len(diagnostics) == (2 if outcome == "still_invalid" else 1)
    assert diagnostics[0]["reason"] == "invalid_structured_output"
    assert {"location": ["gaps", 0, "kind"], "type": "literal_error"} in diagnostics[0]["issues"]
    assert "PRIVATE-" not in json.dumps(final)
    assert final["approval"] is None and not final["tool_observations"]
    if outcome == "recovered":
        assert final["status"] == "succeeded" and model.attempts == 2
        assert final["result"]["missing_information"] == ["待验证对象"]
    elif outcome == "still_invalid":
        assert final["error"] == "MODEL_SCHEMA_INVALID" and model.attempts == 2
    else:
        assert final["error"] == "AGENT_BUDGET_EXCEEDED" and model.attempts == 1


@pytest.mark.parametrize("missing_subject", [False, True])
async def test_planner_defers_r8_endpoint_detail_and_keeps_real_blockers(single, missing_subject):
    recorded = preparation_case("R8", 1)
    detail = recorded["gap"]
    subject = "缺少要核验的故障对象"

    class EndpointPlan(PreparationModel):
        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            schema = kwargs.get("response_model")
            if schema and schema.__name__ == "MultiIntentPlan":
                kind = (
                    "verification_detail"
                    if messages[0].content.startswith("# multi_planner.v4")
                    else "missing_scope"
                )
                reply.structured["gaps"] = [{"kind": kind, "detail": detail}]
                if missing_subject:
                    reply.structured["gaps"].append({"kind": "missing_subject", "detail": subject})
            return reply

    owner, sid, _, cid = await prepare(single)
    text = "帮我拟验证工单，具体接口路径后续核实。" if missing_subject else recorded["input"]
    rid = (await create_run(owner, cid, agent_mode="multi", input=text)).json()["id"]
    url = f"/api/v1/spaces/{sid}/issues"
    before = (await owner.get(url)).json()["items"]
    model = EndpointPlan(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    planned = next(e["payload"] for e in final["events"] if e["type"] == "planned")
    assert planned["missing_required_fields"] == ([subject] if missing_subject else [])
    assert planned["verification_follow_ups"] == [detail]
    assert len((await owner.get(url)).json()["items"]) == len(before)
    if missing_subject:
        assert final["approval"] is None and model.calls == 1 and not model.started
        assert final["result"]["missing_information"] == [subject]
    else:
        assert final["status"] == "waiting_approval" and final["approval"]["status"] == "pending"
        assert f"待核实：{detail}" in final["result"]["missing_information"]


@pytest.mark.parametrize("missing_subject", [False, True])
async def test_planner_defers_r10_endpoint_and_stat_scope_without_waiving_subject(
    single, missing_subject
):
    recorded = preparation_case("R10", 2)
    detail = recorded["gap"]
    subject = "缺少要核验的故障对象"

    class EndpointPlan(PreparationModel):
        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            schema = kwargs.get("response_model")
            if schema and schema.__name__ == "MultiIntentPlan":
                reply.structured["gaps"] = [{"kind": "missing_scope", "detail": detail}]
                reply.structured["research_targets"] = ["查当前空间 v2.1 领取规范"]
                if missing_subject:
                    reply.structured["gaps"].append({"kind": "missing_subject", "detail": subject})
            return reply

    owner, sid, _, cid = await prepare(single)
    text = "帮我拟验证工单，具体接口路径后续核实。" if missing_subject else recorded["input"]
    rid = (await create_run(owner, cid, agent_mode="multi", input=text)).json()["id"]
    url = f"/api/v1/spaces/{sid}/issues"
    before = (await owner.get(url)).json()["items"]
    model = EndpointPlan(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    planned = next(e["payload"] for e in final["events"] if e["type"] == "planned")
    deferred = [
        e["payload"] for e in final["events"] if e["type"] == "planner.verification_detail_deferred"
    ]
    assert detail in planned["verification_follow_ups"]
    assert planned["missing_required_fields"] == ([subject] if missing_subject else [])
    assert len(deferred) == 1 and deferred[0]["gaps"][0]["detail"] == detail
    if missing_subject:
        assert final["result"]["missing_information"] == [subject]
        assert final["approval"] is None and model.calls == 1 and not model.started
        assert not final["tool_observations"]
    else:
        assert final["status"] == "waiting_approval" and final["approval"]["status"] == "pending"
        assert f"待核实：{detail}" in final["result"]["missing_information"]
        assert final["result"]["citations"] and final["result"]["issue_receipt"] is None
        assert model.results == {"research", "analysis"}
    assert len((await owner.get(url)).json()["items"]) == len(before)


@pytest.mark.parametrize("case_key", ["T-D-003:multi-agent:1", "T-D-003:multi-agent:2"])
@pytest.mark.parametrize("missing_subject", [False, True])
async def test_planner_defers_r11_evidence_location_without_waiving_subject(
    single, case_key, missing_subject
):
    recorded = preparation_case("R11", case_key.rsplit(":", 1)[-1])
    detail = recorded["gap"]
    subject = "缺少要核验的故障对象"

    class EvidenceLocationPlan(PreparationModel):
        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            schema = kwargs.get("response_model")
            if schema and schema.__name__ == "MultiIntentPlan":
                reply.structured["gaps"] = [{"kind": "missing_scope", "detail": detail}]
                reply.structured["research_targets"] = ["查当前空间 v2.1 领取规范"]
                if missing_subject:
                    reply.structured["gaps"].append({"kind": "missing_subject", "detail": subject})
            return reply

    owner, sid, _, cid = await prepare(single)
    text = "帮我拟验证工单，具体接口路径后续核实。" if missing_subject else recorded["input"]
    rid = (await create_run(owner, cid, agent_mode="multi", input=text)).json()["id"]
    url = f"/api/v1/spaces/{sid}/issues"
    before = (await owner.get(url)).json()["items"]
    model = EvidenceLocationPlan(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    planned = next(e["payload"] for e in final["events"] if e["type"] == "planned")
    deferred = [
        e["payload"] for e in final["events"] if e["type"] == "planner.verification_detail_deferred"
    ]
    assert detail in planned["verification_follow_ups"]
    assert planned["missing_required_fields"] == ([subject] if missing_subject else [])
    assert len(deferred) == 1 and deferred[0]["gaps"][0]["detail"] == detail
    if missing_subject:
        assert final["result"]["missing_information"] == [subject]
        assert final["approval"] is None and model.calls == 1 and not model.started
        assert not final["tool_observations"]
    else:
        assert final["status"] == "waiting_approval" and final["approval"]["status"] == "pending"
        assert f"待核实：{detail}" in final["result"]["missing_information"]
        assert model.results == {"research", "analysis"}
    assert len((await owner.get(url)).json()["items"]) == len(before)


@pytest.mark.parametrize("missing_subject", [False, True])
async def test_planner_defers_r13_service_endpoint_without_waiving_subject(single, missing_subject):
    recorded = preparation_case("R13", 3)
    detail = recorded["gap"]
    subject = "缺少要核验的故障对象"

    class ServiceEndpointPlan(PreparationModel):
        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            schema = kwargs.get("response_model")
            if schema and schema.__name__ == "MultiIntentPlan":
                reply.structured["gaps"] = [{"kind": "missing_scope", "detail": detail}]
                reply.structured["research_targets"] = ["查当前空间 v2.1 领取规范"]
                if missing_subject:
                    reply.structured["gaps"].append({"kind": "missing_subject", "detail": subject})
            return reply

    owner, sid, _, cid = await prepare(single)
    text = "帮我拟验证工单，具体接口路径后续核实。" if missing_subject else recorded["input"]
    rid = (await create_run(owner, cid, agent_mode="multi", input=text)).json()["id"]
    url = f"/api/v1/spaces/{sid}/issues"
    before = (await owner.get(url)).json()["items"]
    model = ServiceEndpointPlan(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    planned = next(e["payload"] for e in final["events"] if e["type"] == "planned")
    deferred = [
        e["payload"] for e in final["events"] if e["type"] == "planner.verification_detail_deferred"
    ]
    assert detail in planned["verification_follow_ups"]
    assert planned["missing_required_fields"] == ([subject] if missing_subject else [])
    assert len(deferred) == 1 and deferred[0]["gaps"][0]["detail"] == detail
    if missing_subject:
        assert final["result"]["missing_information"] == [subject]
        assert final["approval"] is None and model.calls == 1 and not model.started
        assert not final["tool_observations"]
    else:
        assert final["status"] == "waiting_approval" and final["approval"]["status"] == "pending"
        assert f"待核实：{detail}" in final["result"]["missing_information"]
        assert model.results == {"research", "analysis"}
    assert len((await owner.get(url)).json()["items"]) == len(before)


@pytest.mark.parametrize("repeat,known_usage", [(2, True), (3, True), (3, False)])
async def test_r8_downstream_schema_failures_settle_usage_before_recovery(
    single, repeat, known_usage
):
    recorded = preparation_case("R8", repeat)
    upstream = recorded["upstream_tokens"]
    stage = "SpecialistAnalysis" if repeat == 2 else "AgentAnalysis"
    bad_field = "evidence_ids" if repeat == 2 else "summary"

    class BudgetReplay(PreparationModel):
        repaired_payload = None

        def request_token_bound(self, messages, *, response_model=None, **kwargs):
            name = getattr(response_model, "__name__", "")
            if name == stage:
                payload = json.loads(messages[-1].content)
                if "schema_feedback" not in payload:
                    return 10160 if repeat == 2 else 13354
            if repeat == 2 and name == "AgentAnalysis":
                return 10500
            return super().request_token_bound(messages, response_model=response_model, **kwargs)

        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            used = upstream[self.calls - 1] if self.calls <= len(upstream) else 50
            reply.usage = Usage(input_tokens=used - 20, output_tokens=20, total_tokens=used)
            if self.calls == len(upstream):
                assert kwargs["response_model"].__name__ == stage
                data = {**reply.structured, bad_field: 42, "PRIVATE-FIELD": "PRIVATE-VALUE"}
                body = {
                    "choices": [{"message": {"content": json.dumps(data)}, "finish_reason": "stop"}]
                }
                if known_usage:
                    body["usage"] = reply.usage.model_dump(
                        include={"total_tokens"}, exclude_none=True
                    )
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body))
                ) as http:
                    return await ChatClient(self.settings, http_client=http).complete(
                        messages, **kwargs
                    )
            if getattr(kwargs.get("response_model"), "__name__", "") == stage:
                payload = json.loads(messages[-1].content)
                if "schema_feedback" in payload:
                    self.repaired_payload = payload
                    if stage == "AgentAnalysis":
                        assert "schema_feedback" in payload
                        assert all(
                            set(value) <= {"evidence_ids"}
                            for value in payload["specialists"].values()
                        )
            return reply

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi", input=recorded["input"])).json()["id"]
    model = BudgetReplay(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    event_type = "specialist.schema_invalid" if repeat == 2 else "merge.schema_invalid"
    failures = [e["payload"] for e in final["events"] if e["type"] == event_type]
    assert len(failures) == 1
    assert any(item["location"] == [bad_field] for item in failures[0]["issues"])
    assert "PRIVATE-" not in json.dumps(final)
    if known_usage:
        assert final["status"] == "waiting_approval" and final["approval"]["status"] == "pending"
        assert model.repaired_payload is not None
        assert final["usage_totals"]["tokens"] == sum(upstream) + 50 * (model.calls - len(upstream))
        assert final["result"]["issue_receipt"] is None
    else:
        assert final["error"] == "AGENT_BUDGET_EXCEEDED" and model.calls == len(upstream)
        assert final["usage_totals"]["tokens"] == 29993
        assert final["approval"] is None and model.repaired_payload is None


async def test_research_schema_failure_repairs_once(single):
    class ResearchRepair(PreparationModel):
        failed = False

        async def complete(self, messages, **kwargs):
            schema = kwargs.get("response_model")
            if schema and schema.__name__ == "ResearchResult":
                if not self.failed:
                    self.failed = True
                    raise ModelError(
                        "invalid_structured_output",
                        schema=True,
                        issues=[
                            {
                                "location": ["facts", 0, "evidence_ids"],
                                "type": "value_error",
                            }
                        ],
                    )
                assert "schema_feedback" in json.loads(messages[-1].content)
            return await super().complete(messages, **kwargs)

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = ResearchRepair(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    assert final["approval"]["status"] == "pending"
    failures = [e["payload"] for e in final["events"] if e["type"] == "specialist.schema_invalid"]
    assert len(failures) == 1 and failures[0]["specialist"] == "research"
    assert failures[0]["attempt"] == 1


async def test_draft_schema_failure_repairs_once(single):
    class DraftRepair(PreparationModel):
        failed = False

        async def complete(self, messages, **kwargs):
            schema = kwargs.get("response_model")
            if schema and schema.__name__ == "DraftPreparation":
                if not self.failed:
                    self.failed = True
                    raise ModelError(
                        "invalid_structured_output",
                        schema=True,
                        issues=[{"location": ["candidate", "title"], "type": "value_error"}],
                    )
                assert "schema_feedback" in json.loads(messages[-1].content)
            return await super().complete(messages, **kwargs)

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = DraftRepair(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    assert final["approval"]["status"] == "pending"
    failures = [e["payload"] for e in final["events"] if e["type"] == "draft.schema_invalid"]
    assert len(failures) == 1 and failures[0]["attempt"] == 1


async def test_r10_merge_compacts_before_token_reservation_failure(single):
    recorded = preparation_case("R10", 3)
    upstream = recorded["upstream_tokens"]

    class MergeBudgetReplay(PreparationModel):
        compact_payload = None
        normal_merge_bytes = 0

        def request_token_bound(self, messages, *, response_model=None, **kwargs):
            if getattr(response_model, "__name__", "") == "AgentAnalysis":
                payload = json.loads(messages[-1].content)
                specialists = payload.get("specialists", {})
                compact = all(set(value) <= {"evidence_ids"} for value in specialists.values())
                if compact:
                    return 10500
                self.normal_merge_bytes = len(messages[-1].content.encode())
                return 13354
            return super().request_token_bound(messages, response_model=response_model, **kwargs)

        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            used = upstream[self.calls - 1] if self.calls <= len(upstream) else 50
            reply.usage = Usage(input_tokens=used - 20, output_tokens=20, total_tokens=used)
            schema = kwargs.get("response_model")
            if not schema and messages[0].content.startswith("# research_decide.v"):
                step = self.role_steps["research"]
                if step == 1:
                    reply.tool_calls = [
                        ToolCall(
                            id=f"r10-first-{index}",
                            name="search_knowledge",
                            arguments={"query": "领取", "top_k": 1},
                        )
                        for index in range(2)
                    ]
                elif step == 2:
                    reply.tool_calls = [
                        ToolCall(
                            id=f"r10-over-limit-{index}",
                            name="search_knowledge",
                            arguments={"query": "领取", "top_k": 1},
                        )
                        for index in range(3)
                    ]
                else:
                    reply.tool_calls = [
                        ToolCall(
                            id="r10-reselected",
                            name="search_knowledge",
                            arguments={"query": "领取", "top_k": 1},
                        )
                    ]
                reply.finish_reason = "tool_calls"
            elif schema and schema.__name__ == "AgentAnalysis":
                payload = json.loads(messages[-1].content)
                self.compact_payload = payload
                assert all(
                    set(value) <= {"evidence_ids"} for value in payload["specialists"].values()
                )
                assert all(len(source["excerpt"]) <= 180 for source in payload["sources"])
            return reply

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi", input=recorded["input"])).json()["id"]
    model = MergeBudgetReplay(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    assert final["approval"]["status"] == "pending"
    assert final["result"]["issue_receipt"] is None
    assert model.compact_payload is not None and model.normal_merge_bytes > 0
    assert (
        len(json.dumps(model.compact_payload, ensure_ascii=False).encode())
        < model.normal_merge_bytes
    )
    compacted = [e["payload"] for e in final["events"] if e["type"] == "merge.budget_compacted"]
    assert len(compacted) == 1
    assert compacted[0]["specialists_compact"] is True
    assert compacted[0]["remaining"] == 30000 - sum(upstream)
    assert compacted[0]["max_output_tokens"] == 1600


async def test_r12_draft_compacts_before_token_reservation_failure(single):
    recorded = preparation_case("R12", 1)
    upstream = recorded["upstream_tokens"]

    class DraftBudgetReplay(PreparationModel):
        draft_bounds = 0

        def request_token_bound(self, messages, *, response_model=None, **kwargs):
            if getattr(response_model, "__name__", "") == "DraftPreparation":
                self.draft_bounds += 1
                return 13354 if self.draft_bounds == 1 else 9000
            return super().request_token_bound(messages, response_model=response_model, **kwargs)

        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            used = upstream[self.calls - 1] if self.calls <= len(upstream) else 50
            reply.usage = Usage(input_tokens=used - 20, output_tokens=20, total_tokens=used)
            return reply

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi", input=recorded["input"])).json()["id"]
    model = DraftBudgetReplay(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    assert final["approval"]["status"] == "pending"
    assert final["result"]["issue_receipt"] is None
    compacted = [e["payload"] for e in final["events"] if e["type"] == "draft.budget_compacted"]
    assert len(compacted) == 1
    assert 0 < compacted[0]["remaining"] < 30000
    assert compacted[0]["max_output_tokens"] == 1200
    assert compacted[0]["analysis_compact"] is True


@pytest.mark.parametrize("mixed", [False, True], ids=["summary_mismatch", "mixed_claims"])
async def test_multi_analysis_derives_citations_from_supported_claims(single, mixed):
    class CitationMismatch(PreparationModel):
        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            schema = kwargs.get("response_model")
            if schema and schema.__name__ == "SpecialistAnalysis":
                reply.structured["evidence_ids"] = ["E404", "E404"]
                if mixed:
                    reply.structured["hypotheses"] = [
                        {
                            "text": "DISCARD-UNSUPPORTED-CLAIM",
                            "verification": "不受支持的假设",
                            "evidence_ids": [
                                reply.structured["facts"][0]["evidence_ids"][0],
                                "E404",
                            ],
                        }
                    ]
            elif schema and schema.__name__ == "AgentAnalysis":
                payload = json.loads(messages[-1].content)
                self.merged_specialists = payload["specialists"]
            return reply

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = CitationMismatch(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    analysis = model.merged_specialists["analysis"]
    assert analysis["evidence_ids"] == analysis["facts"][0]["evidence_ids"]
    assert not analysis["hypotheses"]
    assert "DISCARD-UNSUPPORTED-CLAIM" not in json.dumps(final)
    assert "E404" not in final["result"]["citations"]
    assert (
        any("引用范围外的陈述已剔除" in gap for gap in final["result"]["missing_information"])
        == mixed
    )


async def test_ready_flag_cannot_authorize_a_foreign_draft_citation(single):
    owner, sid, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    before = (await owner.get(f"/api/v1/spaces/{sid}/issues")).json()["items"]
    await run_job(single, rid, model=PreparationModel(single.settings, invalid_citation=True))
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "failed" and final["error"] == "INVALID_CITATION"
    assert final["approval"] is None
    assert len((await owner.get(f"/api/v1/spaces/{sid}/issues")).json()["items"]) == len(before)


@pytest.mark.parametrize(
    "version",
    [
        "multi-agent-v1",
        "multi-agent-v2",
        "multi-agent-v3",
        "multi-agent-v4",
        "multi-agent-v5",
        "multi-agent-v6",
        "multi-agent-v7",
        "multi-agent-v8",
        "multi-agent-v9",
        "multi-agent-v10",
        "multi-agent-v11",
        "multi-agent-v12",
        "multi-agent-v13",
        "multi-agent-v14",
    ],
)
async def test_old_multi_version_is_readable_but_never_replayed_under_v15(single, version):
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    async with single.app.state.session_factory() as session, session.begin():
        run = await session.scalar(select(Run).where(Run.id == UUID(rid)))
        run.config_snapshot = {**run.config_snapshot, "graph_version": version}
    model = PreparationModel(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "failed" and final["error"] == "PIPELINE_VERSION_MISMATCH"
    assert final["config_snapshot"]["graph_version"] == version
    assert model.calls == 0 and final["approval"] is None
