import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from backend.tests.integration.test_rag import FixtureChat, create_run, run_job, setup
from backend.tests.integration.test_rag import rag as rag
from sqlalchemy import select

from devpilot.jobs.models import Job
from devpilot.runs.models import Message, Run
from devpilot.runs.runner import execute_rag, fail_stale_runs

pytestmark = pytest.mark.integration


async def test_private_pagination_revision_and_archived_space_writes(rag):
    owner, sid, _, cid = await setup(rag)
    key = str(uuid4())
    body = {"title": "第二个私有主题"}
    first = await owner.post(
        f"/api/v1/spaces/{sid}/conversations", json=body, headers={"Idempotency-Key": key}
    )
    assert (
        await owner.post(
            f"/api/v1/spaces/{sid}/conversations", json=body, headers={"Idempotency-Key": key}
        )
    ).json()["id"] == first.json()["id"]
    listing = (await owner.get(f"/api/v1/spaces/{sid}/conversations?limit=1")).json()
    assert listing["next_cursor"]
    second = (
        await owner.get(
            f"/api/v1/spaces/{sid}/conversations",
            params={"limit": 1, "cursor": listing["next_cursor"]},
        )
    ).json()
    assert second["items"][0]["id"] != listing["items"][0]["id"]
    assert (
        await owner.patch(
            f"/api/v1/conversations/{cid}", json={"title": "更名主题", "expected_revision": 1}
        )
    ).json()["revision"] == 2
    assert (
        await owner.patch(
            f"/api/v1/conversations/{cid}", json={"title": "旧修订", "expected_revision": 1}
        )
    ).status_code == 409
    rid = (await create_run(owner, cid)).json()["id"]
    await run_job(rag, rid)
    newer = (await create_run(owner, cid)).json()["id"]
    await run_job(rag, newer)
    messages = (await owner.get(f"/api/v1/conversations/{cid}?limit=1")).json()
    assert messages["next_cursor"]
    assert (
        await owner.get(
            f"/api/v1/conversations/{cid}", params={"limit": 1, "cursor": messages["next_cursor"]}
        )
    ).json()["messages"]
    runs = (await owner.get(f"/api/v1/spaces/{sid}/runs?limit=1&conversation_id={cid}")).json()
    assert runs["next_cursor"]
    assert (
        len(
            (
                await owner.get(
                    f"/api/v1/spaces/{sid}/runs",
                    params={"limit": 1, "conversation_id": cid, "cursor": runs["next_cursor"]},
                )
            ).json()["items"]
        )
        == 1
    )
    other = (await rag.space(owner, "其他空间"))["id"]
    assert (
        await owner.get(f"/api/v1/spaces/{other}/runs?conversation_id={cid}")
    ).status_code == 404
    assert (
        await owner.post(
            f"/api/v1/spaces/{sid}/archive",
            json={"expected_revision": 1},
            headers={"Idempotency-Key": str(uuid4())},
        )
    ).status_code == 200
    assert (await create_run(owner, cid)).status_code == 409
    assert (
        await owner.post(
            f"/api/v1/spaces/{sid}/conversations",
            json=body,
            headers={"Idempotency-Key": str(uuid4())},
        )
    ).status_code == 409
    assert (
        await owner.patch(
            f"/api/v1/conversations/{cid}", json={"title": "归档后修改", "expected_revision": 2}
        )
    ).status_code == 409


async def test_live_run_heartbeat_and_revocation_stop_generation(rag):
    owner, sid, _, _ = await setup(rag)
    await rag.add(owner, sid, "member", "member")
    member = await rag.login("member")
    cid = (
        await member.post(
            f"/api/v1/spaces/{sid}/conversations",
            json={"title": "心跳权限"},
            headers={"Idempotency-Key": str(uuid4())},
        )
    ).json()["id"]
    rid = (await create_run(member, cid)).json()["id"]
    model = FixtureChat(rag.settings, "pause")
    settings = rag.settings.model_copy(update={"job_heartbeat_seconds": 0.05})
    async with rag.app.state.session_factory() as session:
        job = await session.scalar(select(Job).where(Job.resource_id == UUID(rid)))
    task = asyncio.create_task(
        execute_rag(job.id, 1, settings, rag.app.state.embedding_client, model)
    )
    await asyncio.wait_for(model.entered.wait(), 10)
    await asyncio.sleep(0.15)
    await owner.delete(f"/api/v1/spaces/{sid}/members/{rag.users['member']}?expected_revision=1")
    await asyncio.wait_for(task, 5)
    async with rag.app.state.session_factory() as session:
        final = await session.get(Run, UUID(rid))
        assert final.status == "failed" and final.error == "EXECUTION_INTERRUPTED"
        assert not await session.scalar(
            select(Message.id).where(Message.run_id == UUID(rid), Message.role == "assistant")
        )


@pytest.mark.parametrize("phase", ["after_retrieval", "during_generation"])
async def test_old_generation_cannot_publish_after_ownership_changes(rag, monkeypatch, phase):
    import devpilot.runs.runner as runner

    owner, _, _, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]

    async def supersede():
        async with rag.app.state.session_factory() as session, session.begin():
            job = await session.scalar(select(Job).where(Job.resource_id == UUID(rid)))
            job.dispatch_generation += 1

    if phase == "after_retrieval":
        original = runner.retrieve

        async def retrieve_then_supersede(*args, **kwargs):
            value = await original(*args, **kwargs)
            await supersede()
            return value

        monkeypatch.setattr(runner, "retrieve", retrieve_then_supersede)
        await run_job(rag, rid)
    else:
        model = FixtureChat(rag.settings, "pause")
        task = asyncio.create_task(run_job(rag, rid, model=model))
        await asyncio.wait_for(model.entered.wait(), 10)
        await supersede()
        model.release.set()
        await task
    async with rag.app.state.session_factory() as session:
        assert (await session.get(Run, UUID(rid))).result is None
        assert not await session.scalar(
            select(Message.id).where(Message.run_id == UUID(rid), Message.role == "assistant")
        )


async def test_stale_scan_does_not_take_a_live_workers_lock(rag):
    owner, _, _, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    model = FixtureChat(rag.settings, "pause")
    task = asyncio.create_task(run_job(rag, rid, model=model))
    await asyncio.wait_for(model.entered.wait(), 10)
    async with rag.app.state.session_factory() as session, session.begin():
        job = await session.scalar(select(Job).where(Job.resource_id == UUID(rid)))
        job.heartbeat_at = datetime.now(UTC) - timedelta(seconds=90)
    await fail_stale_runs(rag.settings)
    assert (await owner.get(f"/api/v1/runs/{rid}")).json()["status"] == "running"
    model.release.set()
    await task


async def test_model_timeout_and_unknown_delivery_do_not_publish(rag):
    await execute_rag(
        uuid4(), 1, rag.settings, rag.app.state.embedding_client, rag.app.state.chat_client
    )
    owner, _, _, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    await run_job(rag, rid, model=FixtureChat(rag.settings, "timeout"))
    value = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert value["status"] == "failed" and value["result"] is None


async def test_heartbeat_fences_reassigned_execution_without_overwriting_new_owner(rag):
    owner, _, _, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    model = FixtureChat(rag.settings, "pause")
    async with rag.app.state.session_factory() as session:
        job = await session.scalar(select(Job).where(Job.resource_id == UUID(rid)))
    settings = rag.settings.model_copy(update={"job_heartbeat_seconds": 0.05})
    task = asyncio.create_task(
        execute_rag(job.id, 1, settings, rag.app.state.embedding_client, model)
    )
    await asyncio.wait_for(model.entered.wait(), 10)
    async with rag.app.state.session_factory() as session, session.begin():
        current = await session.get(Job, job.id)
        current.dispatch_generation += 1
    await asyncio.wait_for(task, 5)
    async with rag.app.state.session_factory() as session:
        current = await session.get(Run, UUID(rid))
        assert current.status == "running" and current.result is None
        assert (await session.get(Job, job.id)).dispatch_generation == 2
        assert not await session.scalar(
            select(Message.id).where(Message.run_id == UUID(rid), Message.role == "assistant")
        )


async def test_external_worker_cancellation_propagates_and_stale_scan_releases_conversation(rag):
    owner, _, _, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    model = FixtureChat(rag.settings, "pause")
    task = asyncio.create_task(run_job(rag, rid, model=model))
    await asyncio.wait_for(model.entered.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with rag.app.state.session_factory() as session, session.begin():
        job = await session.scalar(select(Job).where(Job.resource_id == UUID(rid)))
        job.heartbeat_at = datetime.now(UTC) - timedelta(seconds=90)
    await fail_stale_runs(rag.settings)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "queued" and final["recovery_count"] == 1
    assert final["result"] is None
    assert (await create_run(owner, cid)).status_code == 409
    await run_job(rag, rid, generation=2)
    assert (await owner.get(f"/api/v1/runs/{rid}")).json()["status"] == "succeeded"
    assert (await create_run(owner, cid)).status_code == 202


async def test_reassigned_execution_cannot_start_a_citation_repair(rag):
    from devpilot.errors import AppError

    class ReassignedChat(FixtureChat):
        async def complete(self, messages, **kwargs):
            self.calls += 1
            async with rag.app.state.session_factory() as session, session.begin():
                job = await session.scalar(select(Job).where(Job.resource_id == UUID(rid)))
                job.execution_generation += 1
            raise AppError("INVALID_CITATION", "fixture invalid citation")

    owner, _, _, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    model = ReassignedChat(rag.settings)
    await run_job(rag, rid, model=model)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert model.calls == 1 and final["result"] is None
    assert [event["type"] for event in final["events"]] == ["queued", "running", "retrieved"]


async def test_reranked_run_persists_real_evidence_and_separate_call_purposes(rag):
    from devpilot.llm.models import ModelCall

    owner, _, _, cid = await setup(rag)
    rid = (await create_run(owner, cid, config={"mode": "hybrid_rerank"})).json()["id"]
    await run_job(rag, rid)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "succeeded" and final["result"]["citations"]
    async with rag.app.state.session_factory() as session:
        purposes = set(
            await session.scalars(select(ModelCall.purpose).where(ModelCall.run_id == UUID(rid)))
        )
        assert {"query_embedding", "rerank", "rag_answer"} <= purposes


async def test_stale_scan_rechecks_heartbeat_after_candidate_selection(rag, monkeypatch):
    from contextlib import asynccontextmanager

    import devpilot.runs.recovery as recovery

    owner, _, _, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    async with rag.app.state.session_factory() as session, session.begin():
        job = await session.scalar(select(Job).where(Job.resource_id == UUID(rid)))
        job.status = "running"
        job.heartbeat_at = datetime.now(UTC) - timedelta(seconds=90)
        (await session.get(Run, UUID(rid))).status = "running"
    original = recovery.locked_run

    @asynccontextmanager
    async def refreshed_rows(factory, job_id):
        async with original(factory, job_id) as rows:
            rows.job.heartbeat_at = datetime.now(UTC)
            yield rows

    monkeypatch.setattr(recovery, "locked_run", refreshed_rows)
    await fail_stale_runs(rag.settings)
    assert (await owner.get(f"/api/v1/runs/{rid}")).json()["status"] == "running"
