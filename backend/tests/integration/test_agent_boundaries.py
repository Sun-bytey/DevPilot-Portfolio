import asyncio
from uuid import UUID

import pytest
from backend.tests.integration.test_rag import create_run, run_job
from backend.tests.integration.test_rag import rag as rag
from backend.tests.integration.test_single_agent import ScriptedAgent, prepare
from backend.tests.integration.test_single_agent import single as single
from sqlalchemy import select

from devpilot.llm.models import ModelCall
from devpilot.runs.models import Message

pytestmark = pytest.mark.integration


async def test_token_reservation_blocks_model_before_sending_and_is_atomic(single):
    owner, _, _, cid = await prepare(single)
    settings = single.settings.model_copy(update={"agent_max_tokens": 512})
    single.settings = single.app.state.settings = settings
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    model = ScriptedAgent(settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert model.calls == 0 and final["error"] == "AGENT_BUDGET_EXCEEDED"
    assert final["usage_totals"] == {}


async def test_transient_model_retry_has_separate_ledger_and_request_reservation(single):
    from devpilot.llm.client import ModelError

    class RetryOnce(ScriptedAgent):
        async def complete(self, messages, **kwargs):
            if self.calls == 0:
                self.calls += 1
                raise ModelError("transport_error", retryable=True)
            return await super().complete(messages, **kwargs)

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    model = RetryOnce(single.settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert (
        final["status"] == "waiting_approval"
        and final["usage_totals"]["model_requests"] == model.calls == 7
    )
    async with single.app.state.session_factory() as session:
        rows = list(
            await session.scalars(
                select(ModelCall).where(
                    ModelCall.run_id == UUID(rid), ModelCall.purpose == "agent_plan"
                )
            )
        )
        assert len(rows) == 2 and {row.status for row in rows} == {"failed", "succeeded"}


async def test_tool_timeout_retries_only_once_and_counts_both_attempts(single, monkeypatch):
    from devpilot.agent.tools import registry

    original, attempts = registry.execute, []

    async def timeout_search(context, name, args):
        if name == "search_knowledge":
            attempts.append(name)
            raise TimeoutError("isolated fixture timeout")
        return await original(context, name, args)

    monkeypatch.setattr(registry, "execute", timeout_search)
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    await run_job(single, rid, model=ScriptedAgent(single.settings, "analysis"))
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert attempts == ["search_knowledge"] * 2
    assert final["tool_observations"][0]["result"]["error"]["code"] == "TOOL_TIMEOUT"
    assert final["usage_totals"]["tools"] == 4


async def test_source_deleted_during_agent_model_call_blocks_publication(single):
    class Paused(ScriptedAgent):
        def __init__(self, settings):
            super().__init__(settings)
            self.entered, self.release = asyncio.Event(), asyncio.Event()

        async def complete(self, messages, **kwargs):
            if kwargs.get("response_model") is None and self.decisions == 1:
                self.entered.set()
                await self.release.wait()
            return await super().complete(messages, **kwargs)

    owner, sid, uploaded, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    model = Paused(single.settings)
    task = asyncio.create_task(run_job(single, rid, model=model))
    await asyncio.wait_for(model.entered.wait(), 15)
    await owner.delete(
        f"/api/v1/spaces/{sid}/documents/{uploaded['document']['id']}?expected_revision=1"
    )
    model.release.set()
    await task
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "failed" and final["error"] == "SOURCE_UNAVAILABLE"
    assert final["source_unavailable"] and not final["tool_observations"]


async def test_active_deadline_fails_without_a_formal_assistant_message(single):
    class Slow(ScriptedAgent):
        async def complete(self, messages, **kwargs):
            await asyncio.sleep(1)
            return await super().complete(messages, **kwargs)

    owner, _, _, cid = await prepare(single)
    settings = single.settings.model_copy(update={"agent_timeout_seconds": 0.15})
    single.settings = single.app.state.settings = settings
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    await run_job(single, rid, model=Slow(settings))
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "failed" and final["error"] == "TIME_BUDGET_EXCEEDED"
    async with single.app.state.session_factory() as session:
        assert not await session.scalar(
            select(Message.id).where(Message.run_id == UUID(rid), Message.role == "assistant")
        )


@pytest.mark.parametrize("query", ["重复领取", "领取 幂等 X-Request-Key"])
async def test_agent_issue_search_falls_back_to_bounded_terms_with_existing_service(single, query):
    class MultiTerm(ScriptedAgent):
        async def complete(self, messages, **kwargs):
            result = await super().complete(messages, **kwargs)
            for call in result.tool_calls:
                if call.name == "search_issues":
                    call.arguments["query"] = query
            return result

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    await run_job(single, rid, model=MultiTerm(single.settings, "analysis"))
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    found = next(item for item in final["tool_observations"] if item["name"] == "search_issues")
    assert final["status"] == "succeeded" and found["result"]["data"]["issues"]
