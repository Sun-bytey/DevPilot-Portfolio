import json
from uuid import UUID, uuid4

import pytest
from backend.tests.integration.test_rag import create_run, run_job, setup
from backend.tests.integration.test_rag import rag as rag
from pydantic import SecretStr
from sqlalchemy import func, select, text

from devpilot.agent.checkpoints import checkpoint_schema, initialize_checkpoints, inspect_checkpoint
from devpilot.agent.tools.registry import definitions
from devpilot.issues.models import Issue
from devpilot.llm.client import ChatClient
from devpilot.llm.models import ModelCall
from devpilot.llm.schemas import ChatResult, ToolCall
from devpilot.llm.usage import Usage
from devpilot.runs.models import Message
from devpilot.spaces.models import Role

pytestmark = pytest.mark.integration


class ScriptedAgent(ChatClient):
    def __init__(self, settings, mode="draft"):
        self.settings, self.mode = settings, mode
        self.calls, self.decisions, self.answers = 0, 0, 0
        self.tool_definitions = []

    async def complete(self, messages, **kwargs):
        self.calls += 1
        schema = kwargs.get("response_model")
        data = {}
        calls = []
        if schema and schema.__name__ in {"IntentPlan", "MultiIntentPlan"}:
            data = {
                "task_type": (
                    "draft_issue"
                    if self.mode in {"draft", "draft_partial", "deferred_missing"}
                    else "analysis"
                ),
                "normalized_question": "分析领取重复并拟定修复方案",
                "product_version": "v2.1",
                "missing_required_fields": [],
                "plan": ["查规范", "读历史工单", "核对证据并整理结果"],
            }
            if self.mode == "missing":
                data["missing_required_fields"] = ["需要受影响的业务版本"]
            if self.mode == "deferred_missing":
                data["missing_required_fields"] = ["用于提交的测试环境接口地址或提交端点"]
            if schema.__name__ == "MultiIntentPlan":
                data["gaps"] = [
                    {"kind": "missing_scope", "detail": detail}
                    for detail in data.pop("missing_required_fields")
                ]
                data["research_targets"] = []
        elif schema is None:
            self.decisions += 1
            self.tool_definitions.append([tool.name for tool in kwargs.get("tools", [])])
            observations = [json.loads(m.content) for m in messages if m.role == "tool"]
            name, args = None, {}
            if self.mode == "loop":
                name, args = "unknown_tool", {}
            elif self.decisions == 1:
                name, args = "search_knowledge", {"query": "领取", "top_k": 1}
                if self.mode == "bad_args":
                    args["user_id"] = str(uuid4())
                if self.mode == "foreign_issue":
                    name, args = "get_issue", {"issue_id": str(uuid4())}
            elif self.decisions == 2 and self.mode not in {"bad_args", "empty"}:
                name, args = "search_issues", {"query": "领取", "limit": 2}
            elif self.decisions == 3 and observations[-1]["data"].get("issues"):
                name, args = (
                    "get_issue",
                    {"issue_id": observations[-1]["data"]["issues"][0]["issue_id"]},
                )
            elif self.decisions == 4 and self.mode in {
                "draft",
                "draft_partial",
                "deferred_missing",
            }:
                labels = [label for item in observations for label in item["evidence_ids"]]
                name, args = (
                    "propose_issue",
                    {
                        "title": "领取请求重复提交防护",
                        "description": "按资料核对幂等键绑定与原回执。",
                        "steps": ["同 key 同载荷重复提交"],
                        "criteria": ["只产生一条记录并返回相同回执"],
                        "priority": "high",
                        "evidence_ids": list(dict.fromkeys(labels)),
                    },
                )
            if name:
                calls = [ToolCall(id=f"call-{self.decisions}", name=name, arguments=args)]
        else:
            self.answers += 1
            payload = json.loads(messages[-1].content)
            label = payload["sources"][0]["evidence_id"]
            candidate = payload.get("validated_candidate")
            labels = list(dict.fromkeys([label, *(candidate["evidence_ids"] if candidate else [])]))
            if self.mode == "invalid" or self.mode == "repair" and self.answers == 1:
                label, labels = "E404", ["E404"]
            if self.mode == "draft_partial":
                candidate_labels = list(
                    dict.fromkeys(candidate["evidence_ids"] if candidate else [label])
                )
                data = {
                    "status": "insufficient_evidence",
                    "summary": "尚缺实测观测，已形成待人工批准的验证草稿。",
                    "observed_facts": [],
                    "hypotheses": [],
                    "conflicts": [],
                    "recommended_checks": [],
                    "missing_information": ["尚未在实际环境执行验证。"],
                    "citations": candidate_labels,
                    "issue_draft": None,
                }
            else:
                data = {
                    "status": "answered",
                    "summary": "依据规范与历史工单核对幂等处理。",
                    "observed_facts": [
                        {"text": "接口需要保留相同幂等请求键。", "evidence_ids": [label]}
                    ],
                    "hypotheses": [],
                    "conflicts": [],
                    "recommended_checks": [],
                    "missing_information": [],
                    "citations": labels,
                    "issue_draft": None,
                }
        return ChatResult(
            content=json.dumps(data, ensure_ascii=False) if data else "可以整理结果。",
            structured=data if schema else None,
            tool_calls=calls,
            finish_reason="tool_calls" if calls else "stop",
            usage=Usage(input_tokens=600, output_tokens=100, total_tokens=700),
        )


@pytest.fixture
async def single(rag, monkeypatch):
    from backend.tests.mcp_support import direct_mcp

    monkeypatch.setattr("devpilot.mcp.client.connect", direct_mcp)
    settings = rag.settings.model_copy(
        update={
            "llm_provider": "openai-compatible",
            "llm_base_url": "http://127.0.0.1:9",
            "llm_model": "s07-deterministic-fixture",
            "llm_api_key": SecretStr("s07-no-real-model-key"),
        }
    )
    rag.settings = rag.app.state.settings = settings
    await initialize_checkpoints(rag.settings)
    try:
        yield rag
    finally:
        async with rag.app.state.engine.begin() as connection:
            business = await connection.scalar(text("SELECT current_schema()"))
            schema = checkpoint_schema(business)
            assert schema.startswith("s01_test_")
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


async def prepare(single):
    owner, sid, uploaded, cid = await setup(single)
    response = await owner.post(
        f"/api/v1/spaces/{sid}/issues",
        json={
            "title": "领取接口重复请求",
            "description": "超时重试后疑似重复记录。",
            "reproduction_steps": ["重复发送相同请求"],
            "acceptance_criteria": ["返回原回执"],
        },
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 201, response.text
    return owner, sid, uploaded, cid


async def test_native_tool_graph_persists_checkpoint_and_candidate_without_issue_write(single):
    owner, sid, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    model = ScriptedAgent(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    assert final["approval"]["status"] == "pending" and final["approval"]["can_decide"]
    assert final["result"]["issue_draft"]["title"] == "领取请求重复提交防护"
    assert [x["name"] for x in final["tool_observations"]] == [
        "search_knowledge",
        "search_issues",
        "get_issue",
        "propose_issue",
    ]
    assert final["usage_totals"]["tools"] == 4
    assert final["usage_totals"]["model_requests"] == model.calls == 6
    async with single.app.state.session_factory() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(Issue).where(Issue.space_id == UUID(sid))
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ModelCall)
                .where(ModelCall.run_id == UUID(rid), ModelCall.purpose.like("agent_%"))
            )
            == 6
        )
    checkpoint = await inspect_checkpoint(single.settings, rid)
    assert (
        checkpoint["channel_values"]["approval_group_id"] == final["approval"]["approval_group_id"]
    )
    assert checkpoint["channel_values"]["analysis_result"]["issue_draft"]
    serialized = json.dumps(checkpoint, default=str)
    assert single.settings.llm_api_key.get_secret_value() not in serialized
    assert "RunExecutionContext" not in serialized
    assert "session_factory" not in serialized
    # A new saver connection reads the same completed graph state.
    assert (await inspect_checkpoint(single.settings, rid))["id"] == checkpoint["id"]


async def test_validated_candidate_reaches_approval_when_analysis_reports_gap(single):
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    model = ScriptedAgent(single.settings, "draft_partial")
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    assert final["approval"]["status"] == "pending" and final["approval"]["can_decide"]
    assert final["result"]["status"] == "insufficient_evidence"
    assert final["result"]["issue_draft"]["title"] == "领取请求重复提交防护"
    assert final["result"]["missing_information"] == ["尚未在实际环境执行验证。"]


async def test_single_planner_defers_execution_detail_and_reaches_tools(single):
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    model = ScriptedAgent(single.settings, "deferred_missing")
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    planned = next(event for event in final["events"] if event["type"] == "planned")
    assert planned["payload"]["missing_required_fields"] == []
    assert planned["payload"]["verification_follow_ups"] == ["用于提交的测试环境接口地址或提交端点"]
    assert final["status"] == "waiting_approval", final
    assert [item["name"] for item in final["tool_observations"]][-1] == "propose_issue"


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("invalid", "failed"),
        ("repair", "succeeded"),
        ("bad_args", "succeeded"),
        ("missing", "succeeded"),
        ("foreign_issue", "failed"),
        ("loop", "failed"),
    ],
)
async def test_graph_invalid_tools_args_results_and_bounded_termination(single, mode, expected):
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    model = ScriptedAgent(single.settings, mode)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == expected, final
    assert model.calls <= 12
    assert sum(x["type"] == "repairing" for x in final["events"]) <= 1
    if mode == "invalid":
        assert final["error"] == "INVALID_CITATION" and model.answers == 2
    if mode == "loop":
        assert (
            final["error"] == "AGENT_BUDGET_EXCEEDED"
            and final["result"]["status"] == "insufficient_evidence"
        )
    if mode == "bad_args":
        assert final["tool_observations"][0]["result"]["error"]["code"] == "TOOL_ARGUMENT_INVALID"
    if expected == "failed":
        async with single.app.state.session_factory() as session:
            assert not await session.scalar(
                select(Message.id).where(Message.run_id == UUID(rid), Message.role == "assistant")
            )


async def test_viewer_registry_and_draft_intent_are_denied(single):
    assert "propose_issue" not in [item.name for item in definitions(Role.VIEWER)]
    owner, sid, _, _ = await prepare(single)
    await single.add(owner, sid, "viewer", "viewer")
    viewer = await single.login("viewer")
    cid = (
        await viewer.post(
            f"/api/v1/spaces/{sid}/conversations",
            json={"title": "只读分析"},
            headers={"Idempotency-Key": str(uuid4())},
        )
    ).json()["id"]
    rid = (await create_run(viewer, cid, agent_mode="single")).json()["id"]
    await run_job(single, rid, model=ScriptedAgent(single.settings))
    final = (await viewer.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "failed" and final["error"] == "PERMISSION_DENIED"
    assert final["tool_observations"] == []


async def test_model_budget_stops_before_any_extra_http_request(single):
    owner, _, _, cid = await prepare(single)
    settings = single.settings.model_copy(update={"agent_max_model_requests": 2})
    single.settings = single.app.state.settings = settings
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    model = ScriptedAgent(settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert model.calls == 2 and final["error"] == "AGENT_BUDGET_EXCEEDED"


async def test_issue_evidence_uses_immutable_revision_and_deletion_redacts_observations(single):
    owner, sid, uploaded, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    await run_job(single, rid, model=ScriptedAgent(single.settings))
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    sources = [
        (await owner.get(f"/api/v1/runs/{rid}/evidence/{item['id']}")).json()
        for item in final["evidence"]
    ]
    issue = next(item["source"] for item in sources if item["source"].get("kind") == "issue")
    assert issue["revision"] == 1 and not issue["source_stale"]
    await owner.delete(
        f"/api/v1/spaces/{sid}/documents/{uploaded['document']['id']}?expected_revision=1"
    )
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert (
        final["source_unavailable"] and final["result"] is None and not final["tool_observations"]
    )
