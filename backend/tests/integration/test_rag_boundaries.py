import asyncio
from uuid import UUID, uuid4

import pytest
from backend.tests.integration.test_rag import FixtureChat, create_run, run_job, setup
from backend.tests.integration.test_rag import rag as rag
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from devpilot.jobs.models import Job
from devpilot.jobs.service import lock_key
from devpilot.runs.models import Evidence, Message, Run, RunEvent

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("violation", ["active", "owner", "message", "event"])
async def test_database_constraints_block_duplicate_or_cross_owner_records(rag, violation):
    owner, _, _, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    async with rag.app.state.session_factory() as session:
        original = await session.get(Run, UUID(rid))
        values = {column.name: getattr(original, column.name) for column in Run.__table__.columns}
    with pytest.raises(IntegrityError):
        async with rag.app.state.session_factory() as session, session.begin():
            if violation in {"active", "owner"}:
                values.update(id=uuid4(), graph_thread_id=uuid4())
                if violation == "owner":
                    values.update(owner_id=rag.users["viewer"], status="failed")
                session.add(Run(**values))
            elif violation == "message":
                session.add(
                    Message(
                        conversation_id=UUID(cid),
                        run_id=UUID(rid),
                        role="user",
                        content="duplicate",
                    )
                )
            else:
                session.add(
                    RunEvent(run_id=UUID(rid), seq=1, type="forged", event_key="other", payload={})
                )


async def test_same_key_concurrent_run_creation_returns_one_run(rag):
    owner, _, _, cid = await setup(rag)
    key = str(uuid4())
    responses = await asyncio.gather(
        create_run(owner, cid, key=key), create_run(owner, cid, key=key)
    )
    assert all(response.status_code == 202 for response in responses)
    assert len({response.json()["id"] for response in responses}) == 1


async def test_duplicate_worker_cannot_enter_held_run_lock(rag):
    owner, _, _, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    first = FixtureChat(rag.settings, "pause")
    task = asyncio.create_task(run_job(rag, rid, model=first))
    await asyncio.wait_for(first.entered.wait(), 10)
    duplicate = FixtureChat(rag.settings)
    await run_job(rag, rid, model=duplicate)
    assert duplicate.calls == 0
    async with rag.app.state.engine.connect() as connection:
        assert not await connection.scalar(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key(UUID(rid))}
        )
    first.release.set()
    await task
    assert (await owner.get(f"/api/v1/runs/{rid}")).json()["execution_generation"] == 1


async def test_stale_delivery_and_changed_pipeline_do_not_execute(rag):
    owner, _, _, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    async with rag.app.state.session_factory() as session, session.begin():
        job = await session.scalar(select(Job).where(Job.resource_id == UUID(rid)))
        job.dispatch_generation = 2
    await run_job(rag, rid)
    assert (await owner.get(f"/api/v1/runs/{rid}")).json()["status"] == "queued"
    async with rag.app.state.session_factory() as session, session.begin():
        run = await session.get(Run, UUID(rid))
        run.config_snapshot = {**run.config_snapshot, "prompt_hash": "changed"}
    await run_job(rag, rid, generation=2)
    result = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert result["status"] == "failed" and result["error"] == "PIPELINE_VERSION_MISMATCH"
    assert rag.app.state.chat_client.calls == 0


async def test_wrong_locator_or_hash_hides_evidence_and_final_answer(rag):
    owner, _, _, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    await run_job(rag, rid)
    async with rag.app.state.session_factory() as session, session.begin():
        item = await session.scalar(select(Evidence).where(Evidence.run_id == UUID(rid)))
        item.locator = {"page_start": 999, "page_end": 999}
        eid = item.id
    result = (await owner.get(f"/api/v1/runs/{rid}/evidence/{eid}")).json()
    assert result["source_unavailable"] and result["source"] is None
    assert (await owner.get(f"/api/v1/runs/{rid}")).json()["result"] is None


async def test_removed_member_cannot_read_cache_or_private_history_and_queued_job_fails(rag):
    owner, sid, _, _ = await setup(rag)
    await rag.add(owner, sid, "member", "member")
    member = await rag.login("member")
    cid = (
        await member.post(
            f"/api/v1/spaces/{sid}/conversations",
            json={"title": "私有问题"},
            headers={"Idempotency-Key": str(uuid4())},
        )
    ).json()["id"]
    rid = (await create_run(member, cid)).json()["id"]
    assert (await member.post(f"/api/v1/spaces/{sid}/search", json={"query": "领取"})).json()[
        "hits"
    ]
    removed = await owner.delete(
        f"/api/v1/spaces/{sid}/members/{rag.users['member']}?expected_revision=1"
    )
    assert removed.status_code == 204
    for path in [f"/runs/{rid}", f"/conversations/{cid}"]:
        assert (await member.get("/api/v1" + path)).status_code == 404
    assert (
        await member.post(f"/api/v1/spaces/{sid}/search", json={"query": "领取"})
    ).status_code == 404
    await run_job(rag, rid)
    async with rag.app.state.session_factory() as session:
        assert (await session.get(Run, UUID(rid))).status == "failed"


async def test_search_rechecks_deletion_after_rerank_awaits(rag):
    owner, sid, source, _ = await setup(rag)
    model = FixtureChat(rag.settings, "pause")
    rag.app.state.chat_client = model
    task = asyncio.create_task(
        owner.post(
            f"/api/v1/spaces/{sid}/search",
            json={"query": "领取", "config": {"mode": "hybrid_rerank"}},
        )
    )
    await asyncio.wait_for(model.entered.wait(), 10)
    await owner.delete(
        f"/api/v1/spaces/{sid}/documents/{source['document']['id']}?expected_revision=1"
    )
    model.release.set()
    assert (await task).json()["hits"] == []


async def test_rerank_actual_timeout_is_recorded_and_falls_back(rag):
    owner, sid, _, _ = await setup(rag)
    rag.app.state.settings = rag.settings.model_copy(update={"rerank_timeout_seconds": 0.01})
    rag.app.state.chat_client = FixtureChat(rag.settings, "pause")
    response = await owner.post(
        f"/api/v1/spaces/{sid}/search", json={"query": "领取", "config": {"mode": "hybrid_rerank"}}
    )
    assert response.json()["warnings"] == ["RERANK_TIMEOUT"] and response.json()["hits"]


async def test_one_bounded_citation_repair_can_succeed_without_publishing_first_answer(rag):
    class RepairOnce(FixtureChat):
        async def complete(self, messages, **kwargs):
            self.mode = "invalid" if self.calls == 0 else "valid"
            return await super().complete(messages, **kwargs)

    owner, _, _, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    model = RepairOnce(rag.settings)
    await run_job(rag, rid, model=model)
    value = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert value["status"] == "succeeded" and model.calls == 2
    assert [item["type"] for item in value["events"]] == [
        "queued",
        "running",
        "retrieved",
        "repairing",
        "succeeded",
    ]
    async with rag.app.state.session_factory() as session:
        messages = list(
            await session.scalars(
                select(Message).where(Message.run_id == UUID(rid), Message.role == "assistant")
            )
        )
        assert len(messages) == 1
