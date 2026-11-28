from uuid import UUID

import pytest
from backend.tests.integration.test_rag import create_run, run_job
from backend.tests.integration.test_rag import rag as rag
from backend.tests.integration.test_single_agent import ScriptedAgent, prepare
from backend.tests.integration.test_single_agent import single as single
from sqlalchemy import select

from devpilot.agent.state import IntentPlan
from devpilot.jobs.models import Job
from devpilot.llm.client import ModelError
from devpilot.llm.models import ModelCall
from devpilot.llm.schemas import ChatMessage
from devpilot.llm.usage import Usage
from devpilot.runs.models import Message, Run

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("boundary", ["authorize", "event", "charge", "model"])
async def test_superseded_context_cannot_emit_charge_or_send_after_execution_changes(
    single, monkeypatch, boundary
):
    import devpilot.agent.graph as graph

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    model = ScriptedAgent(single.settings)

    async def reassign():
        async with single.app.state.session_factory() as session, session.begin():
            run = await session.get(Run, UUID(rid))
            job = await session.scalar(select(Job).where(Job.resource_id == run.id))
            run.execution_generation = job.execution_generation = 2

    async def interrupted(context, question):
        original = context.authorize
        if boundary == "authorize":
            await reassign()
            await context.authorize()
        else:

            async def authorized_then_reassigned():
                actor = await original()
                await reassign()
                return actor

            context.authorize = authorized_then_reassigned
            if boundary == "event":
                await context.event("forged_after_reassignment", {})
            elif boundary == "charge":
                await context.charge("steps")
            else:
                await context.model(
                    [ChatMessage(role="user", content="task")],
                    IntentPlan,
                    "agent_plan",
                    "planner.v1",
                )
        raise AssertionError("Superseded operation must be rejected")

    monkeypatch.setattr(graph, "execute_graph", interrupted)
    await run_job(single, rid, model=model)
    result = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert model.calls == 0 and result["usage_totals"] == {}
    assert result["execution_generation"] == 2 and result["result"] is None
    assert [item["type"] for item in result["events"]] == ["queued", "running"]
    async with single.app.state.session_factory() as session:
        assert not await session.scalar(select(ModelCall.id).where(ModelCall.run_id == UUID(rid)))
        assert not await session.scalar(
            select(Message.id).where(Message.run_id == UUID(rid), Message.role == "assistant")
        )


@pytest.mark.parametrize(
    "failure,expected_calls", [("timeout", 2), ("transient", 2), ("permanent", 1)]
)
async def test_model_failure_retry_is_bounded_and_unknown_usage_retained(
    single, failure, expected_calls
):
    class Failing(ScriptedAgent):
        async def complete(self, messages, **kwargs):
            self.calls += 1
            if failure == "timeout":
                raise TimeoutError("deterministic timeout")
            raise ModelError("fixture_failure", retryable=failure == "transient")

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    model = Failing(single.settings)
    await run_job(single, rid, model=model)
    result = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert result["status"] == "failed" and model.calls == expected_calls
    assert result["usage_totals"]["model_requests"] == expected_calls
    assert result["usage_totals"]["tokens"] > 0
    async with single.app.state.session_factory() as session:
        calls = list(await session.scalars(select(ModelCall).where(ModelCall.run_id == UUID(rid))))
        assert len(calls) == expected_calls and all(call.status == "failed" for call in calls)
        assert all(call.cost_estimate is None for call in calls)


async def test_successful_model_without_usage_keeps_conservative_reservation(single):
    class Unknown(ScriptedAgent):
        async def complete(self, messages, **kwargs):
            result = await super().complete(messages, **kwargs)
            result.usage = Usage()
            return result

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    model = Unknown(single.settings, "missing")
    await run_job(single, rid, model=model)
    result = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert result["status"] == "succeeded" and model.calls == 1
    assert result["usage_totals"]["tokens"] > 0
    async with single.app.state.session_factory() as session:
        call = await session.scalar(select(ModelCall).where(ModelCall.run_id == UUID(rid)))
        assert call.usage["total_tokens"] is None and call.cost_estimate is None


@pytest.mark.parametrize("invalid", ["scope", "duplicate_calls"])
async def test_graph_rejects_model_scope_change_and_duplicate_calls_before_tools(single, invalid):
    class Invalid(ScriptedAgent):
        async def complete(self, messages, **kwargs):
            result = await super().complete(messages, **kwargs)
            if invalid == "scope" and kwargs.get("response_model") is IntentPlan:
                result.structured["product_version"] = "v0.0"
            if invalid == "duplicate_calls" and result.tool_calls:
                result.tool_calls.append(result.tool_calls[0].model_copy())
            return result

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    await run_job(single, rid, model=Invalid(single.settings))
    result = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert result["status"] == "failed"
    assert result["error"] == (
        "VERSION_SCOPE_MISMATCH" if invalid == "scope" else "INVALID_TOOL_CALL"
    )
    assert result["tool_observations"] == []


async def test_existing_checkpoint_prevents_a_second_graph_replay_before_publication(
    single, monkeypatch
):
    import devpilot.agent.graph as graph

    original = graph.execute_graph

    async def replay(context, question):
        await original(context, question)
        return await original(context, question)

    monkeypatch.setattr(graph, "execute_graph", replay)
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    model = ScriptedAgent(single.settings, "analysis")
    await run_job(single, rid, model=model)
    result = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert model.calls == 6 and result["error"] == "CHECKPOINT_ALREADY_EXISTS"
    async with single.app.state.session_factory() as session:
        assert not await session.scalar(
            select(Message.id).where(Message.run_id == UUID(rid), Message.role == "assistant")
        )
