import asyncio
import json
from uuid import UUID, uuid4

import pytest
from backend.tests.integration.test_rag import create_run, run_job
from backend.tests.integration.test_rag import rag as rag
from backend.tests.integration.test_single_agent import ScriptedAgent, prepare
from backend.tests.integration.test_single_agent import single as single
from sqlalchemy import func, select

from devpilot.agent.graph import graph_snapshot
from devpilot.errors import AppError
from devpilot.issues.models import Issue
from devpilot.jobs.models import Job
from devpilot.llm.schemas import ChatResult, ToolCall
from devpilot.llm.usage import Usage
from devpilot.runs.models import Message

pytestmark = pytest.mark.integration


class MultiFixture(ScriptedAgent):
    def __init__(self, settings, variant="parallel", issue_id=None):
        super().__init__(settings, mode="draft" if variant == "draft" else "analysis")
        self.variant, self.issue_id = variant, issue_id
        self.role_steps = {"research": 0, "analysis": 0}
        self.started, self.results, self.cancelled = set(), set(), set()
        self.both = asyncio.Event()
        self.paused, self.release = asyncio.Event(), asyncio.Event()
        self.local_labels = {}

    async def complete(self, messages, **kwargs):
        schema = kwargs.get("response_model")
        name = schema.__name__ if schema else ""
        if name in {"IntentPlan", "MultiIntentPlan", "AgentAnalysis"} or (
            schema is None and messages[0].content.startswith("# coordinator.v2")
        ):
            return await super().complete(messages, **kwargs)
        self.calls += 1
        data, calls = {}, []
        if name == "DelegationPlan":
            data = {
                "tasks": []
                if self.variant == "fallback"
                else [
                    {"role": "research", "task": "检索领取规则"},
                    {
                        "role": "analysis",
                        "task": "核对领取证据",
                        "depends_on": ["research"]
                        if self.variant in {"dependent", "draft"}
                        else [],
                    },
                ]
            }
            if self.variant == "research_only":
                data["tasks"] = data["tasks"][:1]
        elif name in {"IssueDraft", "DraftPreparation"}:
            payload = json.loads(messages[-1].content)
            data = {
                "title": "领取接口幂等回执核验",
                "description": "自编资料的核验任务。",
                "steps": ["同键重复提交"],
                "criteria": ["返回原回执"],
                "priority": "medium",
                "evidence_ids": payload["analysis"]["citations"],
            }
            if name == "DraftPreparation":
                data = {
                    "status": "ready",
                    "summary": "已准备待人工批准的核验草稿。",
                    "candidate": data,
                    "missing_required_fields": [],
                }
        elif name in {"ResearchResult", "SpecialistAnalysis"}:
            role = "research" if name == "ResearchResult" else "analysis"
            self.results.add(role)
            if self.variant == "pause_result":
                self.paused.set()
                await self.release.wait()
            payload = json.loads(messages[-1].content)
            label = payload["sources"][0]["evidence_id"]
            if self.variant == "foreign_labels" and role == "research":
                await asyncio.wait_for(self.both.wait(), 10)
                label = self.local_labels["analysis"][0]
            data = {
                "evidence_ids": [label],
                "facts": [{"text": "自编领取规范要求保留请求键与回执。", "evidence_ids": [label]}],
                "gaps": [],
            }
            if self.variant == "bad_citation" and role == "analysis":
                data["evidence_ids"] = ["E404"]
                data["facts"][0]["evidence_ids"] = ["E404"]
        else:
            role = (
                "research"
                if messages[0].content.startswith(("# research.v1", "# research_decide.v1"))
                else "analysis"
            )
            self.role_steps[role] += 1
            step = self.role_steps[role]
            self.tool_definitions.append([tool.name for tool in kwargs.get("tools", [])])
            if step == 1:
                self.started.add(role)
                if len(self.started) == 2:
                    self.both.set()
                if self.variant == "parallel":
                    await asyncio.wait_for(self.both.wait(), 10)
                if self.variant == "pause":
                    if len(self.started) == 2:
                        self.paused.set()
                    try:
                        await self.release.wait()
                    except asyncio.CancelledError:
                        self.cancelled.add(role)
                        raise
                if (
                    self.variant == "both_timeout"
                    or self.variant == "local_timeout"
                    and role == "analysis"
                ):
                    raise TimeoutError("explicit fixture timeout")
                tool, arguments = "search_knowledge", {"query": "领取", "top_k": 1}
                if self.variant == "foreign_labels" and role == "analysis":
                    tool, arguments = "get_issue", {"issue_id": self.issue_id}
                if self.variant in {"write", "delegate"} and role == "analysis":
                    tool, arguments = (
                        ("propose_issue" if self.variant == "write" else "delegate"),
                        {},
                    )
                calls = [ToolCall(id=f"{role}-{step}", name=tool, arguments=arguments)]
                if self.variant == "duplicate" and role == "analysis":
                    calls = [calls[0], calls[0]]
            else:
                observations = [
                    json.loads(message.content) for message in messages if message.role == "tool"
                ]
                self.local_labels[role] = [
                    label for observation in observations for label in observation["evidence_ids"]
                ]
                if self.variant == "foreign_labels" and len(self.local_labels) == 2:
                    self.both.set()
        return ChatResult(
            content=json.dumps(data, ensure_ascii=False) if data else "核验当前证据。",
            structured=data if schema else None,
            tool_calls=calls,
            finish_reason="tool_calls" if calls else "stop",
            usage=Usage(input_tokens=30, output_tokens=20, total_tokens=50),
        )


@pytest.mark.parametrize("variant", ["parallel", "dependent", "fallback", "research_only"])
async def test_multi_scheduling_and_checkpoint_evidence(single, variant):
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = MultiFixture(single.settings, variant)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "succeeded", final
    assert final["config_snapshot"]["graph_version"] == "multi-agent-v15"
    assert final["result"]["citations"] and final["result"]["issue_receipt"] is None
    events = final["events"]
    starts = [event for event in events if event["type"] == "specialist.started"]
    ends = [event for event in events if event["type"] == "specialist.completed"]
    if variant == "parallel":
        assert len(starts) == len(ends) == 2
        assert max(event["seq"] for event in starts) < min(event["seq"] for event in ends)
        assert len(final["evidence"]) == 1
    elif variant == "dependent":
        assert ends[0]["payload"]["specialist"] == "research"
        assert ends[0]["seq"] < starts[1]["seq"]
    elif variant == "fallback":
        assert not starts
    else:
        assert len(starts) == len(ends) == 1
    assert (
        all("propose_issue" not in names for names in model.tool_definitions)
        if variant != "fallback"
        else True
    )
    snapshot = await graph_snapshot(single.settings, UUID(rid))
    assert snapshot.values["agent_mode"] == "multi"


@pytest.mark.parametrize(
    "variant", ["local_timeout", "bad_citation", "write", "delegate", "foreign_labels", "duplicate"]
)
async def test_local_failure_retains_only_verified_sibling_results(single, variant):
    owner, sid, _, cid = await prepare(single)
    issues = (await owner.get(f"/api/v1/spaces/{sid}/issues")).json()["items"]
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = MultiFixture(single.settings, variant, issues[0]["id"])
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "succeeded", final
    failures = [event for event in final["events"] if event["type"] == "specialist.failed"]
    assert len(failures) == 1 and final["result"]["missing_information"]
    snapshot = await graph_snapshot(single.settings, UUID(rid))
    passed = next(
        value["result"]
        for value in snapshot.values["specialists"].values()
        if value["status"] == "succeeded"
    )
    assert set(final["result"]["citations"]) <= set(passed["evidence_ids"])
    assert final["result"]["issue_draft"] is None
    async with single.app.state.session_factory() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(Issue).where(Issue.space_id == UUID(sid))
            )
            == 1
        )


@pytest.mark.parametrize(
    "field,limit,key",
    [
        ("agent_max_model_requests", 3, "model_requests"),
        ("agent_max_steps", 2, "steps"),
        ("agent_max_tools", 1, "tools"),
        ("agent_max_tokens", 9000, "tokens"),
    ],
)
async def test_parallel_children_cannot_reset_global_budget(single, field, limit, key):
    settings = single.settings.model_copy(update={field: limit})
    single.settings = single.app.state.settings = settings
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = MultiFixture(settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "failed" and final["error"] == "AGENT_BUDGET_EXCEEDED", final
    assert final["usage_totals"][key] <= limit
    assert final["result"]["status"] == "insufficient_evidence"
    assert not final["result"]["observed_facts"] and final["result"]["issue_draft"] is None


async def test_multi_approval_resume_never_repeats_models_or_issue_creation(single):
    owner, sid, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = MultiFixture(single.settings, "draft")
    await run_job(single, rid, model=model)
    pending = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert pending["status"] == "waiting_approval", pending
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
    before = model.calls
    await run_job(single, rid, model=model, generation=2)
    await run_job(single, rid, model=model, generation=2)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "succeeded" and final["result"]["issue_receipt"]
    assert model.calls == before
    async with single.app.state.session_factory() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(Issue).where(Issue.space_id == UUID(sid))
            )
            == 2
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Message)
                .where(Message.run_id == UUID(rid), Message.role == "assistant")
            )
            == 1
        )


async def test_all_specialists_failed_returns_insufficiency_without_invented_facts(single):
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = MultiFixture(single.settings, "both_timeout")
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "succeeded" and final["result"]["status"] == "insufficient_evidence"
    assert not final["result"]["observed_facts"] and not final["result"]["citations"]
    assert final["result"]["issue_draft"] is None and model.calls == 4
    assert len([event for event in final["events"] if event["type"] == "specialist.failed"]) == 2


async def test_cancel_stops_both_parallel_model_tasks(single):
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = MultiFixture(single.settings, "pause")
    task = asyncio.create_task(run_job(single, rid, model=model))
    try:
        await asyncio.wait_for(model.paused.wait(), 15)
        assert (await owner.post(f"/api/v1/runs/{rid}/cancel")).status_code == 200
    finally:
        model.release.set()
        await asyncio.wait_for(task, 15)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "cancelled" and not final["result"]
    assert final["usage_totals"].get("tools", 0) == 0 and model.calls == 4


async def test_material_deletion_during_parallel_models_blocks_publication(single):
    owner, sid, uploaded, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    model = MultiFixture(single.settings, "pause_result")
    task = asyncio.create_task(run_job(single, rid, model=model))
    try:
        await asyncio.wait_for(model.paused.wait(), 15)
        removed = await owner.delete(
            f"/api/v1/spaces/{sid}/documents/{uploaded['document']['id']}?expected_revision=1"
        )
        assert removed.status_code == 204
    finally:
        model.release.set()
        await asyncio.wait_for(task, 15)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "failed" and final["error"] == "SOURCE_UNAVAILABLE", final


async def test_saved_specialists_resume_without_repeating_their_models(single, monkeypatch):
    from devpilot.agent import graph

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="multi")).json()["id"]
    original = graph.analyze

    async def stopped(*args):
        raise AppError("MODEL_TIMEOUT", "Explicit checkpoint boundary fixture")

    monkeypatch.setattr(graph, "analyze", stopped)
    model = MultiFixture(single.settings)
    await run_job(single, rid, model=model)
    failed = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert failed["error"] == "MODEL_TIMEOUT" and failed["can_retry"]
    before = model.calls
    monkeypatch.setattr(graph, "analyze", original)
    response = await owner.post(
        f"/api/v1/runs/{rid}/retry", headers={"Idempotency-Key": str(uuid4())}
    )
    assert response.status_code == 200, response.text
    async with single.app.state.session_factory() as session:
        job = await session.scalar(select(Job).where(Job.resource_id == UUID(rid)))
        generation = job.dispatch_generation
    await run_job(single, rid, model=model, generation=generation)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "succeeded", final
    assert model.calls == before + 1
    assert len([event for event in final["events"] if event["type"] == "specialist.completed"]) == 2
    assert final["recovery_count"] == 1
