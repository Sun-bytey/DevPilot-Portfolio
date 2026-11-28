import asyncio
import json
from uuid import uuid4

import pytest
from backend.tests.contract.test_mcp_contract import alive
from backend.tests.contract.test_mcp_contract import seeded as seeded
from backend.tests.integration.test_multi_agent import MultiFixture
from backend.tests.integration.test_multi_preparation import PreparationModel
from backend.tests.integration.test_rag import create_run, run_job

from devpilot.llm.schemas import ToolCall

pytestmark = pytest.mark.integration


async def test_new_preparation_contract_uses_real_stdio_and_preserves_pending_boundary(seeded):
    seed = seeded
    seed.harness.app.state.embedding_client = seed.embedding
    rid = (await create_run(seed.owner, seed.cid, agent_mode="multi")).json()["id"]
    model = PreparationModel(seed.settings)
    await run_job(seed.harness, rid, model=model)
    pending = (await seed.owner.get(f"/api/v1/runs/{rid}")).json()
    assert pending["status"] == "waiting_approval", pending
    assert pending["config_snapshot"]["graph_version"] == "multi-agent-v15"
    assert "尚无实验观测结果" in pending["result"]["missing_information"]
    assert pending["approval"]["status"] == "pending"
    assert pending["result"]["issue_receipt"] is None
    assert all(item["name"] != "create_approved_issue" for item in pending["tool_observations"])


async def test_multi_cancellation_cleans_the_shared_real_mcp_session(seeded, caplog):
    caplog.set_level("INFO", logger="devpilot.mcp.client")
    seed = seeded
    seed.harness.app.state.embedding_client = seed.embedding
    rid = (await create_run(seed.owner, seed.cid, agent_mode="multi")).json()["id"]
    model = MultiFixture(seed.settings, "pause")
    task = asyncio.create_task(run_job(seed.harness, rid, model=model))
    try:
        await asyncio.wait_for(model.paused.wait(), 15)
        assert (await seed.owner.post(f"/api/v1/runs/{rid}/cancel")).status_code == 200
    finally:
        model.release.set()
        await asyncio.wait_for(task, 15)
    final = (await seed.owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "cancelled" and model.calls == 4
    processes = [
        record.fields["pid"]
        for record in caplog.records
        if record.getMessage() == "mcp_session_opened"
    ]
    assert len(processes) == 1 and not alive(processes[0])


async def test_non_document_label_is_a_recorded_read_miss_through_real_stdio(seeded):
    class ReadMiss(PreparationModel):
        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            if not messages[0].content.startswith("# specialist_decide.v4"):
                return reply
            if self.role_steps["analysis"] == 1:
                args = {"issue_id": seeded.issue["id"]}
                name = "get_issue"
            else:
                observed = json.loads(next(m.content for m in messages if m.role == "tool"))
                args = {"evidence_id": observed["evidence_ids"][0]}
                name = "read_document_excerpt"
            reply.tool_calls = [
                ToolCall(id=f"analysis-{self.role_steps['analysis']}", name=name, arguments=args)
            ]
            reply.finish_reason = "tool_calls"
            return reply

    seed = seeded
    seed.harness.app.state.embedding_client = seed.embedding

    async def issue_state():
        items = (await seed.owner.get(f"/api/v1/spaces/{seed.sid}/issues")).json()["items"]
        return [
            {key: value for key, value in item.items() if key != "observed_at"} for item in items
        ]

    before = await issue_state()
    rid = (await create_run(seed.owner, seed.cid, agent_mode="multi")).json()["id"]
    await run_job(seed.harness, rid, model=ReadMiss(seed.settings))
    final = (await seed.owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    assert final["approval"]["status"] == "pending"
    assert final["result"]["citations"] and final["result"]["issue_receipt"] is None
    assert any(
        "证据分析子任务有原文未能读取" in gap for gap in final["result"]["missing_information"]
    )
    trace = next(
        item for item in final["tool_observations"] if item["name"] == "read_document_excerpt"
    )
    issue = next(item for item in final["tool_observations"] if item["name"] == "get_issue")
    assert trace["arguments"]["evidence_id"] in issue["result"]["evidence_ids"]
    assert not trace["result"]["ok"] and not trace["result"]["evidence_ids"]
    assert trace["result"]["error"]["code"] == "DOCUMENT_EVIDENCE_NOT_FOUND"
    assert await issue_state() == before


@pytest.mark.parametrize("target", ["missing", "other_space"])
async def test_multi_issue_read_miss_preserves_scoped_evidence_through_real_stdio(seeded, target):
    seed = seeded
    seed.harness.app.state.embedding_client = seed.embedding
    issue_id = str(uuid4())
    if target == "other_space":
        sid = (await seed.harness.space(seed.owner, "独立隔离空间"))["id"]
        created = await seed.owner.post(
            f"/api/v1/spaces/{sid}/issues",
            json={
                "title": "OTHER-SPACE-FIXTURE",
                "description": "OTHER-SPACE-FIXTURE",
                "reproduction_steps": ["只用于空间隔离断言"],
                "acceptance_criteria": ["其他空间不可见"],
            },
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert created.status_code == 201
        issue_id = created.json()["id"]

    class IssueMiss(PreparationModel):
        async def complete(self, messages, **kwargs):
            reply = await super().complete(messages, **kwargs)
            if (
                messages[0].content.startswith("# specialist_decide.")
                and self.role_steps["analysis"] == 1
            ):
                reply.tool_calls = [
                    ToolCall(id="issue-miss", name="get_issue", arguments={"issue_id": issue_id})
                ]
                reply.finish_reason = "tool_calls"
            return reply

    rid = (await create_run(seed.owner, seed.cid, agent_mode="multi")).json()["id"]
    await run_job(seed.harness, rid, model=IssueMiss(seed.settings))
    run = (await seed.owner.get(f"/api/v1/runs/{rid}")).json()
    assert run["status"] == "waiting_approval" and run["approval"]["status"] == "pending", run
    assert run["result"]["issue_receipt"] is None
    assert any("有工单未能读取" in gap for gap in run["result"]["missing_information"])
    miss = next(t for t in run["tool_observations"] if t["name"] == "get_issue")
    assert miss["arguments"]["issue_id"] == issue_id
    assert miss["result"]["error"]["code"] == "ISSUE_NOT_AVAILABLE"
    assert miss["result"]["data"] == {} and miss["result"]["evidence_ids"] == []
    assert "OTHER-SPACE-FIXTURE" not in json.dumps(run)


@pytest.mark.parametrize("variant", ["parallel", "dependent", "draft"])
async def test_production_multi_runner_uses_shared_real_stdio_and_cleans_child(
    seeded, caplog, variant
):
    caplog.set_level("INFO", logger="devpilot.mcp.client")
    seed = seeded
    seed.harness.app.state.embedding_client = seed.embedding
    rid = (await create_run(seed.owner, seed.cid, agent_mode="multi")).json()["id"]
    model = MultiFixture(seed.settings, variant)
    await run_job(seed.harness, rid, model=model)
    result = (await seed.owner.get(f"/api/v1/runs/{rid}")).json()
    assert result["status"] == ("waiting_approval" if variant == "draft" else "succeeded"), result
    processes = [
        record.fields["pid"]
        for record in caplog.records
        if record.getMessage() == "mcp_session_opened"
    ]
    assert len(processes) == 1 and all(not alive(pid) for pid in processes)
    assert (
        len([event for event in result["events"] if event["type"] == "specialist.completed"]) == 2
    )
    assert result["usage_totals"]["tools"] == (3 if variant == "draft" else 2)
    if variant == "draft":
        approval = result["approval"]
        decided = await seed.owner.post(
            f"/api/v1/approvals/{approval['id']}/decision",
            json={
                "decision": "approve",
                "expected_revision": approval["draft_revision"],
                "payload_hash": approval["payload_hash"],
            },
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert decided.status_code == 200
        before = model.calls
        await run_job(seed.harness, rid, model=model, generation=2)
        final = (await seed.owner.get(f"/api/v1/runs/{rid}")).json()
        assert final["status"] == "succeeded" and final["result"]["issue_receipt"]
        assert model.calls == before
        processes = [
            record.fields["pid"]
            for record in caplog.records
            if record.getMessage() == "mcp_session_opened"
        ]
        assert len(processes) == 2 and all(not alive(pid) for pid in processes)
