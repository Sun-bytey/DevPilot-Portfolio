import asyncio
from uuid import UUID, uuid4

import pytest
from backend.tests.integration.test_rag import create_run, run_job
from backend.tests.integration.test_rag import rag as rag
from backend.tests.integration.test_single_agent import prepare
from backend.tests.integration.test_single_agent import single as single
from backend.tests.resilience.support import FixtureAgent
from backend.tests.resilience.test_run_recovery import approve
from sqlalchemy import func, select

from devpilot.issues import service
from devpilot.issues.models import Issue
from devpilot.runs.models import ApprovalRequest, Run, RunEvent
from devpilot.spaces.models import Space, SpaceMember

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("winner", ["cancel", "write"])
async def test_cancel_and_real_issue_transaction_have_truthful_ordered_outcome(
    single, monkeypatch, winner
):
    owner, sid, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    await run_job(single, rid, model=FixtureAgent(single.settings))
    pending = (await owner.get(f"/api/v1/runs/{rid}")).json()
    await approve(owner, pending)
    entered, release = asyncio.Event(), asyncio.Event()
    original = service.create_from_approval

    async def gated(context, group):
        if winner == "write":
            result = await original(context, group)
        entered.set()
        await release.wait()
        return result if winner == "write" else await original(context, group)

    monkeypatch.setattr(service, "create_from_approval", gated)
    task = asyncio.create_task(
        run_job(single, rid, model=FixtureAgent(single.settings), generation=2)
    )
    await asyncio.wait_for(entered.wait(), 10)
    cancellation = (await owner.post(f"/api/v1/runs/{rid}/cancel")).json()
    assert cancellation["status"] == ("succeeded" if winner == "write" else "cancelling")
    release.set()
    await task
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == ("succeeded" if winner == "write" else "cancelled")
    async with single.app.state.session_factory() as session:
        assert await session.scalar(
            select(func.count()).select_from(Issue).where(Issue.space_id == UUID(sid))
        ) == (2 if winner == "write" else 1)
        count = await session.scalar(
            select(func.count())
            .select_from(RunEvent)
            .where(RunEvent.run_id == UUID(rid), RunEvent.type == "issue.created")
        )
        assert count == (1 if winner == "write" else 0)
    if winner == "write":
        assert final["result"]["issue_receipt"] == cancellation["result"]["issue_receipt"]


async def test_approved_member_revoked_before_write_cannot_create(single, monkeypatch):
    owner, sid, _, _ = await prepare(single)
    await single.add(owner, sid, "member", "member")
    member = await single.login("member")
    cid = (
        await member.post(
            f"/api/v1/spaces/{sid}/conversations",
            json={"title": "撤权竞争"},
            headers={"Idempotency-Key": str(uuid4())},
        )
    ).json()["id"]
    rid = (await create_run(member, cid, agent_mode="single")).json()["id"]
    await run_job(single, rid, model=FixtureAgent(single.settings))
    await approve(member, (await member.get(f"/api/v1/runs/{rid}")).json())
    entered, release = asyncio.Event(), asyncio.Event()
    original = service.create_from_approval

    async def gated(context, group):
        entered.set()
        await release.wait()
        return await original(context, group)

    monkeypatch.setattr(service, "create_from_approval", gated)
    task = asyncio.create_task(
        run_job(single, rid, model=FixtureAgent(single.settings), generation=2)
    )
    await asyncio.wait_for(entered.wait(), 10)
    async with single.app.state.session_factory() as session, session.begin():
        await session.scalar(select(Space).where(Space.id == UUID(sid)).with_for_update())
        membership = await session.get(SpaceMember, (UUID(sid), single.users["member"]))
        await session.delete(membership)
    release.set()
    await task
    assert (await member.get(f"/api/v1/runs/{rid}")).status_code == 404
    async with single.app.state.session_factory() as session:
        assert (await session.get(Run, UUID(rid))).status == "failed"
        assert (
            await session.scalar(
                select(func.count()).select_from(Issue).where(Issue.space_id == UUID(sid))
            )
            == 1
        )
        approval = await session.scalar(
            select(ApprovalRequest).where(ApprovalRequest.run_id == UUID(rid))
        )
        assert approval.status == "superseded"
