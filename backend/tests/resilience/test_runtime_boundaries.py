import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from backend.tests.integration.test_rag import create_run, run_job
from backend.tests.integration.test_rag import rag as rag
from backend.tests.integration.test_single_agent import prepare
from backend.tests.integration.test_single_agent import single as single
from backend.tests.resilience.support import FixtureAgent
from sqlalchemy import func, select, text

from devpilot.jobs.dispatcher import dispatch_once
from devpilot.jobs.models import Job, JobOutbox
from devpilot.llm.client import ModelError
from devpilot.llm.ledger import recorded_completion, recorded_query_embedding
from devpilot.llm.models import ModelCall
from devpilot.runs.events import append_event, prune_events
from devpilot.runs.locking import locked_run
from devpilot.runs.models import Run, RunEvent
from devpilot.runs.recovery import recover_runs

pytestmark = pytest.mark.integration


async def test_lost_queue_delivery_and_stale_generation_recover_same_task(single):
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    delivered = []

    async def lose(jid, generation):
        delivered.append((jid, generation))

    await dispatch_once(single.settings, lose)
    assert len(delivered) == 1
    assert await recover_runs(single.settings, now=datetime.now(UTC) + timedelta(seconds=90)) == 1
    stale = FixtureAgent(single.settings)
    await run_job(single, rid, model=stale, generation=1)
    assert stale.calls == 0
    await dispatch_once(single.settings, lose)
    assert delivered[1][1] == 2
    await run_job(single, rid, model=FixtureAgent(single.settings), generation=2)
    assert (await owner.get(f"/api/v1/runs/{rid}")).json()["status"] == "waiting_approval"
    async with single.app.state.session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(JobOutbox)
                .where(JobOutbox.job_id == delivered[0][0])
            )
            == 2
        )


async def test_retry_keeps_same_checkpoint_and_unknown_usage_reservations(single):
    class Unavailable(FixtureAgent):
        async def complete(self, *args, **kwargs):
            self.calls += 1
            raise ModelError("isolated transport", retryable=True)

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    model = Unavailable(single.settings)
    await run_job(single, rid, model=model)
    initial = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert initial["can_retry"] and initial["usage_totals"]["model_requests"] == 2
    for generation in range(2, 3):
        key = str(uuid4())
        retry = await owner.post(f"/api/v1/runs/{rid}/retry", headers={"Idempotency-Key": key})
        assert retry.status_code == 200, retry.text
        duplicate = await owner.post(f"/api/v1/runs/{rid}/retry", headers={"Idempotency-Key": key})
        assert duplicate.json()["recovery_count"] == generation - 1
        await run_job(single, rid, model=FixtureAgent(single.settings), generation=generation)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "waiting_approval", final
    assert final["recovery_count"] == 1 and final["usage_totals"]["model_requests"] == 8
    assert final["usage_totals"]["tokens"] >= initial["usage_totals"]["tokens"]


async def test_three_recovery_limit_does_not_reset_cumulative_model_usage(single):
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    for count in range(3):
        async with single.app.state.session_factory() as session, session.begin():
            run = await session.get(Run, UUID(rid))
            run.status, run.recoverable, run.error = "failed", True, "WORKER_INTERRUPTED"
            run.usage_totals = {"model_requests": 2, "tokens": 1000}
        response = await owner.post(
            f"/api/v1/runs/{rid}/retry", headers={"Idempotency-Key": str(uuid4())}
        )
        assert response.status_code == 200 and response.json()["recovery_count"] == count + 1
    async with single.app.state.session_factory() as session, session.begin():
        run = await session.get(Run, UUID(rid))
        run.status, run.recoverable = "failed", True
    assert (
        await owner.post(f"/api/v1/runs/{rid}/retry", headers={"Idempotency-Key": str(uuid4())})
    ).status_code == 409
    assert (await owner.get(f"/api/v1/runs/{rid}")).json()["usage_totals"] == {
        "model_requests": 2,
        "tokens": 1000,
    }


@pytest.mark.parametrize("action", ["cancel", "timeout"])
async def test_live_cancellation_and_timeout_stop_model_without_issue(single, action):
    class Paused(FixtureAgent):
        def __init__(self, settings):
            super().__init__(settings)
            self.entered = asyncio.Event()

        async def complete(self, *args, **kwargs):
            self.entered.set()
            await asyncio.Event().wait()

    settings = single.settings.model_copy(
        update={
            "job_heartbeat_seconds": 0.05,
            "agent_timeout_seconds": 0.2 if action == "timeout" else 300,
        }
    )
    single.settings = single.app.state.settings = settings
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    model = Paused(settings)
    task = asyncio.create_task(run_job(single, rid, model=model))
    if action == "cancel":
        await asyncio.wait_for(model.entered.wait(), 10)
        response = await owner.post(f"/api/v1/runs/{rid}/cancel")
        assert response.json()["status"] == "cancelling"
    await asyncio.wait_for(task, 10)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == ("cancelled" if action == "cancel" else "failed")
    assert not final["can_retry"] and final["approval"] is None
    if action == "timeout":
        assert final["error"] == "TIME_BUDGET_EXCEEDED" and final["active_seconds"] >= 0.2


async def test_setup_time_consumes_active_deadline_before_any_model_request(single, monkeypatch):
    from devpilot.runs import runner

    owner, _, _, cid = await prepare(single)
    settings = single.settings.model_copy(update={"agent_timeout_seconds": 0.05})
    single.settings = single.app.state.settings = settings
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    original = runner._authorized

    async def slow_authorization(rows):
        actor = await original(rows)
        await asyncio.sleep(0.1)
        return actor

    monkeypatch.setattr(runner, "_authorized", slow_authorization)
    model = FixtureAgent(settings)
    await run_job(single, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "failed" and final["error"] == "TIME_BUDGET_EXCEEDED"
    assert model.calls == 0 and not final["can_retry"]


@pytest.mark.parametrize("kind", ["chat", "embedding"])
async def test_call_ledger_cannot_take_job_lock_before_heartbeat_run_lock(single, kind):
    owner, sid, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    factory = single.app.state.session_factory
    async with factory() as session, session.begin():
        run = await session.get(Run, UUID(rid))
        job = await session.scalar(select(Job).where(Job.resource_id == run.id))
        run.status = job.status = "running"
        jid = job.id

    async def call():
        if kind == "chat":
            return await recorded_completion(
                factory,
                single.settings,
                FixtureAgent(single.settings),
                [],
                None,
                purpose="lock_order_probe",
                prompt_version="fixture",
                run_id=UUID(rid),
                job_id=jid,
            )
        return await recorded_query_embedding(
            factory,
            single.settings,
            single.app.state.embedding_client,
            "领取",
            run_id=UUID(rid),
            job_id=jid,
        )

    from devpilot.errors import AppError
    from devpilot.spaces.models import Space

    task = None
    try:
        async with factory() as heartbeat, heartbeat.begin():
            await heartbeat.scalar(select(Space).where(Space.id == UUID(sid)).with_for_update())
            await heartbeat.scalar(select(Run).where(Run.id == UUID(rid)).with_for_update())
            pid = await heartbeat.scalar(text("SELECT pg_backend_pid()"))
            task = asyncio.create_task(call())
            deadline = asyncio.get_running_loop().time() + 10
            while not await heartbeat.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks "
                    "WHERE NOT granted AND :pid = ANY(pg_blocking_pids(pid)))"
                ),
                {"pid": pid},
            ):
                assert not task.done()
                assert asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0.01)
            # Legacy FK insertion held a job KEY SHARE here and made this lock fail.
            assert (
                await heartbeat.scalar(
                    select(Job.id).where(Job.id == jid).with_for_update(nowait=True)
                )
                == jid
            )
    finally:
        if task:
            await asyncio.wait_for(task, 10)
    async with factory() as session, session.begin():
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ModelCall)
                .where(
                    ModelCall.run_id == UUID(rid),
                    ModelCall.purpose.in_(["lock_order_probe", "query_embedding"]),
                )
            )
            == 1
        )
        (await session.get(Run, UUID(rid))).status = "cancelled"
        (await session.get(Job, jid)).status = "cancelled"
    with pytest.raises(AppError, match="任务执行权已变化"):
        await call()


async def test_expired_deadline_is_authoritative_when_elapsed_clock_is_coarse(single, monkeypatch):
    from devpilot.agent import graph
    from devpilot.runs import runner

    owner, _, _, cid = await prepare(single)
    settings = single.settings.model_copy(update={"agent_timeout_seconds": 0.05})
    single.settings = single.app.state.settings = settings
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    monkeypatch.setattr(runner, "monotonic", lambda: 0.0)

    async def pause(context, question):
        await asyncio.Event().wait()

    monkeypatch.setattr(graph, "execute_graph", pause)
    await run_job(single, rid, model=FixtureAgent(settings))
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["error"] == "TIME_BUDGET_EXCEEDED" and not final["can_retry"]


async def test_incompatible_graph_and_busy_conversation_block_retry(single):
    from devpilot.agent.graph import single_snapshot

    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    async with single.app.state.session_factory() as session, session.begin():
        run = await session.get(Run, UUID(rid))
        run.status, run.recoverable = "failed", True
        run.config_snapshot = {**run.config_snapshot, "graph_version": "unsupported"}
    retry = await owner.post(f"/api/v1/runs/{rid}/retry", headers={"Idempotency-Key": str(uuid4())})
    assert retry.status_code == 409 and retry.json()["error"]["code"] == "PIPELINE_VERSION_MISMATCH"
    async with single.app.state.session_factory() as session, session.begin():
        run = await session.get(Run, UUID(rid))
        run.config_snapshot = {
            **run.config_snapshot,
            "graph_version": single_snapshot(single.settings)["graph_version"],
        }
    assert (await create_run(owner, cid, agent_mode="single")).status_code == 202
    retry = await owner.post(f"/api/v1/runs/{rid}/retry", headers={"Idempotency-Key": str(uuid4())})
    assert retry.status_code == 409 and retry.json()["error"]["code"] == "CONVERSATION_BUSY"


async def test_concurrent_event_commits_replay_and_retention_gap(single):
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    async with single.app.state.session_factory() as session:
        jid = await session.scalar(select(Job.id).where(Job.resource_id == UUID(rid)))

    async def append(index):
        async with locked_run(single.app.state.session_factory, jid) as rows:
            append_event(rows.session, rows.run, "tool_completed", {"index": index})

    await asyncio.gather(*(append(index) for index in range(12)))
    await owner.post(f"/api/v1/runs/{rid}/cancel")
    snapshot = (await owner.get(f"/api/v1/runs/{rid}")).json()
    seqs = [item["seq"] for item in snapshot["events"]]
    assert seqs == list(range(1, snapshot["last_seq"] + 1))
    response = await owner.get(
        f"/api/v1/runs/{rid}/events?after_seq=4", headers={"Last-Event-ID": "6"}
    )
    actual = [int(line[4:]) for line in response.text.splitlines() if line.startswith("id: ")]
    assert actual == list(range(7, snapshot["last_seq"] + 1))
    async with single.app.state.session_factory() as session, session.begin():
        old = list(
            await session.scalars(
                select(RunEvent).where(RunEvent.run_id == UUID(rid), RunEvent.seq <= 4)
            )
        )
        for event in old:
            event.created_at = datetime.now(UTC) - timedelta(days=31)
    assert await prune_events(single.settings) == 4
    expired = await owner.get(f"/api/v1/runs/{rid}/events?after_seq=0")
    assert expired.status_code == 410 and expired.json()["error"]["code"] == "EVENT_HISTORY_EXPIRED"
    snapshot = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert snapshot["events_min_seq"] == 5 and snapshot["history_truncated"]
    assert snapshot["events"][0]["seq"] == 5
