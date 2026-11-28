import asyncio
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from backend.tests.integration.test_rag import create_run, run_job
from backend.tests.integration.test_rag import rag as rag
from backend.tests.integration.test_single_agent import prepare
from backend.tests.integration.test_single_agent import single as single
from backend.tests.resilience.support import FixtureAgent
from sqlalchemy import func, select

from devpilot.agent.graph import graph_snapshot
from devpilot.issues.models import Issue
from devpilot.jobs.models import Job
from devpilot.runs.models import Message, Run, RunEvent, ToolObservation
from devpilot.runs.process_lock import ProcessLock
from devpilot.runs.recovery import recover_runs

pytestmark = pytest.mark.integration


async def crash(single, jid, generation, fault):
    settings = single.settings
    environment = os.environ.copy()
    environment.update(
        DATABASE_URL=settings.database_url.get_secret_value(),
        REDIS_URL=settings.redis_url.get_secret_value(),
        EMBEDDING_PROFILE=settings.embedding_profile,
        LLM_PROVIDER=settings.llm_provider,
        LLM_BASE_URL=settings.llm_base_url,
        LLM_MODEL=settings.llm_model,
        LLM_API_KEY=settings.llm_api_key.get_secret_value(),
        EXECUTION_LOCK_ROOT=str(settings.execution_lock_root),
        S09_FAULT=fault,
    )

    def run():
        return subprocess.run(
            [
                sys.executable,
                str(Path(__file__).with_name("worker_process.py")),
                str(jid),
                str(generation),
            ],
            env=environment,
            capture_output=True,
            timeout=90,
        )

    result = await asyncio.to_thread(run)
    assert result.returncode == 86, result.stderr.decode("utf-8", errors="replace")[-3000:]


async def job(single, rid):
    async with single.app.state.session_factory() as session:
        return await session.scalar(
            select(Job).where(Job.resource_id == UUID(rid), Job.kind == "rag_run")
        )


async def approve(owner, snapshot):
    approval = snapshot["approval"]
    response = await owner.post(
        f"/api/v1/approvals/{approval['id']}/decision",
        json={
            "decision": "approve",
            "expected_revision": approval["draft_revision"],
            "payload_hash": approval["payload_hash"],
        },
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "fault", ["before_interrupt", "after_interrupt", "during_model", "after_tool_observation"]
)
async def test_real_process_exit_recovers_original_run_and_preserves_draft_and_budget(
    single, fault
):
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    initial_job = await job(single, rid)
    await crash(single, initial_job.id, 1, fault)
    before = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert before["status"] == "running"
    await recover_runs(single.settings, now=datetime.now(UTC) + timedelta(seconds=90))
    recovered = await job(single, rid)
    model = FixtureAgent(single.settings)
    await run_job(single, rid, model=model, generation=recovered.dispatch_generation)
    after = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert after["id"] == rid and after["status"] == "waiting_approval", after
    assert after["approval"]["status"] == "pending" and after["usage_totals"][
        "model_requests"
    ] >= before["usage_totals"].get("model_requests", 0)
    if fault in {"before_interrupt", "after_interrupt"}:
        assert model.calls == 0 and before["approval"]["id"] == after["approval"]["id"]
        assert before["approval"]["payload_hash"] == after["approval"]["payload_hash"]
    if fault == "after_tool_observation":
        async with single.app.state.session_factory() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(ToolObservation)
                    .where(
                        ToolObservation.run_id == UUID(rid), ToolObservation.call_id == "fixture-1"
                    )
                )
                == 1
            )
    assert (await graph_snapshot(single.settings, UUID(rid))).values["approval_group_id"] == after[
        "approval"
    ]["approval_group_id"]


@pytest.mark.parametrize("fault", ["before_issue_commit", "after_issue_commit"])
async def test_real_process_exit_on_either_side_of_issue_commit_has_one_stable_receipt(
    single, fault
):
    owner, sid, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    model = FixtureAgent(single.settings)
    await run_job(single, rid, model=model)
    pending = (await owner.get(f"/api/v1/runs/{rid}")).json()
    await approve(owner, pending)
    jid = (await job(single, rid)).id
    await crash(single, jid, 2, fault)
    committed = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert committed["status"] == ("succeeded" if fault == "after_issue_commit" else "running")
    await recover_runs(single.settings, now=datetime.now(UTC) + timedelta(seconds=90))
    recovered = await job(single, rid)
    resumed = FixtureAgent(single.settings)
    await run_job(single, rid, model=resumed, generation=recovered.dispatch_generation)
    await run_job(single, rid, model=resumed, generation=recovered.dispatch_generation)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "succeeded", final
    assert resumed.calls == 0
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
        events = list(
            await session.scalars(
                select(RunEvent).where(
                    RunEvent.run_id == UUID(rid), RunEvent.type == "issue.created"
                )
            )
        )
        assert len(events) == 1
        issue = await session.get(Issue, UUID(final["result"]["issue_receipt"]["issue_id"]))
        assert issue.title == pending["approval"]["payload"]["title"]
    if fault == "after_issue_commit":
        assert committed["result"]["issue_receipt"] == final["result"]["issue_receipt"]


async def test_database_lock_loss_without_process_exit_requires_operator(single):
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    with ProcessLock(single.settings, UUID(rid)):
        async with single.app.state.session_factory() as session, session.begin():
            row = await job(single, rid)
            current = await session.get(Job, row.id)
            current.status, current.heartbeat_at = (
                "running",
                datetime.now(UTC) - timedelta(seconds=90),
            )
            (await session.get(Run, UUID(rid))).status = "running"
        assert await recover_runs(single.settings) == 0
        blocked = (await owner.get(f"/api/v1/runs/{rid}")).json()
        assert blocked["error"] == "RECOVERY_REQUIRES_OPERATOR" and not blocked["can_retry"]
    assert await recover_runs(single.settings, operator_run=UUID(rid)) == 1
    assert (await owner.get(f"/api/v1/runs/{rid}")).json()["status"] == "queued"
