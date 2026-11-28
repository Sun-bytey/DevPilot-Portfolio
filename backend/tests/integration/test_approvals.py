import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from backend.tests.integration.test_rag import create_run, run_job
from backend.tests.integration.test_rag import rag as rag
from backend.tests.integration.test_single_agent import ScriptedAgent, prepare
from backend.tests.integration.test_single_agent import single as single
from sqlalchemy import func, select

from devpilot.agent.checkpoints import saver
from devpilot.agent.graph import build_graph
from devpilot.audit.models import AuditLog
from devpilot.issues.models import Issue, IssueRevision
from devpilot.jobs.models import Job, JobOutbox
from devpilot.runs.approvals import expire_waiting, payload_hash
from devpilot.runs.models import ApprovalRequest, Message
from devpilot.spaces.models import Space, SpaceMember

pytestmark = pytest.mark.integration


async def test_unknown_approval_is_private_for_decision_and_edit(single):
    owner = await single.login("owner")
    aid = str(uuid4())
    payload = {
        "title": "不存在审批的访问验证",
        "description": "不得泄露审批信息",
        "steps": ["核对访问"],
        "criteria": ["返回不可见"],
        "priority": "medium",
        "evidence_ids": ["E1"],
    }
    response = await owner.patch(
        f"/api/v1/approvals/{aid}", json={"expected_revision": 1, "payload": payload}
    )
    assert response.status_code == 404
    assert (
        await decision(owner, {"id": aid, "draft_revision": 1, "payload_hash": "a" * 64})
    ).status_code == 404


async def waiting(single):
    owner, sid, uploaded, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    model = ScriptedAgent(single.settings)
    jid = await run_job(single, rid, model=model)
    snapshot = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert snapshot["status"] == "waiting_approval", snapshot
    return owner, sid, uploaded, rid, jid, model, snapshot["approval"]


async def decision(owner, approval, *, decide="approve", key=None, **override):
    return await owner.post(
        f"/api/v1/approvals/{approval['id']}/decision",
        json={
            "decision": decide,
            "expected_revision": approval["draft_revision"],
            "payload_hash": approval["payload_hash"],
            **override,
        },
        headers={"Idempotency-Key": key or str(uuid4())},
    )


async def created(single, rid):
    async with single.app.state.session_factory() as session:
        return list(
            await session.scalars(
                select(Issue)
                .join(
                    ApprovalRequest,
                    ApprovalRequest.id == Issue.source_approval_id,
                )
                .where(ApprovalRequest.run_id == UUID(rid))
            )
        )


async def test_interrupt_is_durable_edit_approve_resume_writes_exact_payload_once(single):
    owner, sid, _, rid, jid, model, approval = await waiting(single)
    async with saver(single.settings) as checkpointer:
        state = await build_graph(checkpointer).aget_state({"configurable": {"thread_id": rid}})
    assert state.next == ("wait_approval",)
    assert any(task.interrupts for task in state.tasks)
    assert not await created(single, rid)
    async with single.app.state.session_factory() as session:
        assert (await session.get(Job, jid)).status == "waiting"
        assert not await session.scalar(
            select(Message.id).where(Message.run_id == UUID(rid), Message.role == "assistant")
        )
    payload = {
        **approval["payload"],
        "title": "人工审阅后的领取幂等修复",
        "description": "第一行\n第二行",
        "priority": "critical",
    }
    edited = await owner.patch(
        f"/api/v1/approvals/{approval['id']}", json={"expected_revision": 1, "payload": payload}
    )
    assert edited.status_code == 200, edited.text
    new = edited.json()
    assert new["draft_revision"] == 2 and new["id"] != approval["id"]
    assert new["approval_group_id"] == approval["approval_group_id"]
    assert new["payload_hash"] == payload_hash(payload)
    assert (await decision(owner, approval)).status_code == 409
    assert (await decision(owner, new)).status_code == 200
    calls = model.calls
    await asyncio.gather(
        run_job(single, rid, model=model, generation=2),
        run_job(single, rid, model=model, generation=2),
    )
    await run_job(single, rid, model=model, generation=2)
    assert model.calls == calls
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "succeeded", final
    issues = await created(single, rid)
    assert len(issues) == 1
    issue = issues[0]
    assert issue.title == payload["title"] and issue.description == payload["description"]
    assert (
        issue.reproduction_steps == payload["steps"]
        and issue.acceptance_criteria == payload["criteria"]
    )
    assert issue.priority == payload["priority"] and issue.space_id == UUID(sid)
    assert final["result"]["issue_receipt"]["issue_no"] == issue.issue_no
    assert final["approval"]["status"] == "executed"
    cancelled = (await owner.post(f"/api/v1/runs/{rid}/cancel")).json()
    assert (
        cancelled["status"] == "succeeded"
        and cancelled["result"]["issue_receipt"] == final["result"]["issue_receipt"]
    )
    assert sum(x["type"] == "issue.created" for x in final["events"]) == 1
    async with single.app.state.session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(IssueRevision)
                .where(IssueRevision.issue_id == issue.id)
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Message)
                .where(Message.run_id == UUID(rid), Message.role == "assistant")
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.resource_id == issue.id, AuditLog.action == "issue.create")
            )
            == 1
        )
        assert (await session.get(ApprovalRequest, UUID(approval["id"]))).status == "superseded"
        assert (
            await session.scalar(
                select(func.count()).select_from(JobOutbox).where(JobOutbox.job_id == jid)
            )
            == 2
        )


async def test_concurrent_approval_response_loss_and_retries_return_same_receipt(single):
    owner, _, _, rid, _, model, approval = await waiting(single)
    key = str(uuid4())
    responses = await asyncio.gather(decision(owner, approval, key=key), decision(owner, approval))
    assert [r.status_code for r in responses] == [200, 200]
    await run_job(single, rid, model=model, generation=2)
    first = (await decision(owner, approval, key=key)).json()
    second = (await decision(owner, approval)).json()
    assert first["result"]["issue_receipt"] == second["result"]["issue_receipt"]
    assert len(await created(single, rid)) == 1


@pytest.mark.parametrize("change", ["hash", "revision", "extra_payload"])
async def test_stale_or_forged_decision_cannot_create(single, change):
    owner, _, _, rid, _, model, approval = await waiting(single)
    override = (
        {"payload_hash": "0" * 64}
        if change == "hash"
        else {"expected_revision": 99}
        if change == "revision"
        else {"payload": approval["payload"]}
    )
    result = await decision(owner, approval, **override)
    assert result.status_code == (422 if change == "extra_payload" else 409)
    await run_job(single, rid, model=model, generation=1)
    assert not await created(single, rid)


@pytest.mark.parametrize(
    "case",
    [
        "reject",
        "expire_read",
        "expire_dispatch",
        "expired_decide",
        "cancel_pending",
        "cancel_approved",
        "corpus_before",
        "corpus_after",
        "revoke_after",
    ],
)
async def test_invalidated_approval_never_writes(single, case):
    owner, sid, _, rid, _, model, approval = await waiting(single)
    if case == "reject":
        assert (await decision(owner, approval, decide="reject")).status_code == 200
    if case in {"corpus_after", "revoke_after", "cancel_approved"}:
        assert (await decision(owner, approval)).status_code == 200
    if case.startswith("expire") or case == "expired_decide":
        async with single.app.state.session_factory() as session, session.begin():
            row = await session.get(ApprovalRequest, UUID(approval["id"]))
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        if case == "expire_dispatch":
            await expire_waiting(single.app.state.session_factory)
        elif case == "expired_decide":
            assert (await decision(owner, approval)).status_code == 409
        else:
            assert (await owner.get(f"/api/v1/runs/{rid}")).json()["status"] == "cancelled"
    if case.startswith("corpus"):
        async with single.app.state.session_factory() as session, session.begin():
            space = await session.get(Space, UUID(sid))
            space.corpus_revision += 1
        if case == "corpus_before":
            assert (await decision(owner, approval)).status_code == 409
    if case == "revoke_after":
        async with single.app.state.session_factory() as session, session.begin():
            from devpilot.auth.models import User

            user = await session.get(User, single.users["owner"])
            user.is_active = False
    if case.startswith("cancel"):
        assert (await owner.post(f"/api/v1/runs/{rid}/cancel")).status_code == 200
    await run_job(single, rid, model=model, generation=2)
    assert not await created(single, rid)


@pytest.mark.parametrize("change", ["viewer_before", "viewer_after", "remove_after"])
async def test_real_member_permission_change_blocks_approval_write(single, change):
    owner, sid, _, _ = await prepare(single)
    await single.add(owner, sid, "member", "member")
    member = await single.login("member")
    cid = (
        await member.post(
            f"/api/v1/spaces/{sid}/conversations",
            json={"title": "成员审批"},
            headers={"Idempotency-Key": str(uuid4())},
        )
    ).json()["id"]
    rid = (await create_run(member, cid, agent_mode="single")).json()["id"]
    model = ScriptedAgent(single.settings)
    await run_job(single, rid, model=model)
    approval = (await member.get(f"/api/v1/runs/{rid}")).json()["approval"]
    if change != "viewer_before":
        assert (await decision(member, approval)).status_code == 200
    async with single.app.state.session_factory() as session, session.begin():
        row = await session.get(SpaceMember, (UUID(sid), single.users["member"]))
        if change == "remove_after":
            await session.delete(row)
        else:
            row.role = "viewer"
    if change == "viewer_before":
        assert (await decision(member, approval)).status_code == 403
    else:
        await run_job(single, rid, model=model, generation=2)
    assert not await created(single, rid)


async def test_sse_committed_order_cursor_and_private_scope(single):
    owner, sid, _, rid, _, model, approval = await waiting(single)
    assert (await decision(owner, approval)).status_code == 200
    await run_job(single, rid, model=model, generation=2)
    final = (await owner.get(f"/api/v1/runs/{rid}")).json()
    stream = await owner.get(
        f"/api/v1/runs/{rid}/events?after_seq=1", headers={"Last-Event-ID": "2"}
    )
    assert stream.status_code == 200 and stream.headers["x-accel-buffering"] == "no"
    seq = [int(line[4:]) for line in stream.text.splitlines() if line.startswith("id: ")]
    assert seq == list(range(3, final["last_seq"] + 1))
    assert "event: issue.created" in stream.text and "event: run.completed" in stream.text
    assert "event: tool.started" in stream.text and "event: tool.completed" in stream.text
    assert (
        await owner.get(f"/api/v1/runs/{rid}/events", headers={"Last-Event-ID": "bad"})
    ).status_code == 422
    assert (await owner.get(f"/api/v1/runs/{rid}/events?after_seq=99999")).status_code == 409
    await single.add(owner, sid, "viewer", "viewer")
    viewer = await single.login("viewer")
    assert (await viewer.get(f"/api/v1/runs/{rid}/events")).status_code == 404
    assert (await decision(viewer, approval)).status_code == 404


async def test_sse_rechecks_revoked_session_before_next_read(single):
    from devpilot.runs.sse import stream

    owner, _, _, rid, _, _, _ = await waiting(single)
    snapshot = (await owner.get(f"/api/v1/runs/{rid}")).json()

    async def connected():
        return False

    request = SimpleNamespace(
        app=single.app, cookies=dict(owner.cookies), is_disconnected=connected
    )
    generator = stream(request, UUID(rid), snapshot["last_seq"] - 1)
    assert "approval.required" in await anext(generator)
    assert (await owner.post("/api/v1/auth/logout")).status_code == 204
    assert "access.closed" in await anext(generator)
    with pytest.raises(StopAsyncIteration):
        await anext(generator)


async def test_sse_heartbeat_and_client_disconnect_close_stream(single, monkeypatch):
    from devpilot.runs import sse

    owner, _, _, rid, _, _, _ = await waiting(single)
    snapshot = (await owner.get(f"/api/v1/runs/{rid}")).json()
    disconnected = False

    async def closed():
        return disconnected

    ticks = iter([0.0, 16.0, 16.0])
    monkeypatch.setattr(sse, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    request = SimpleNamespace(app=single.app, cookies=dict(owner.cookies), is_disconnected=closed)
    generator = sse.stream(request, UUID(rid), snapshot["last_seq"])
    assert await anext(generator) == ": heartbeat\n\n"
    disconnected = True
    with pytest.raises(StopAsyncIteration):
        await anext(generator)


async def test_concurrent_edit_only_one_revision_wins_and_approved_is_immutable(single):
    owner, _, _, rid, _, _, approval = await waiting(single)
    url = f"/api/v1/approvals/{approval['id']}"
    body = {"expected_revision": 1, "payload": {**approval["payload"], "title": "并发窗口审阅修订"}}
    results = await asyncio.gather(owner.patch(url, json=body), owner.patch(url, json=body))
    assert sorted(row.status_code for row in results) == [200, 409]
    current = next(row.json() for row in results if row.status_code == 200)
    assert current["draft_revision"] == 2
    assert (await decision(owner, current)).status_code == 200
    assert (
        await owner.patch(
            f"/api/v1/approvals/{current['id']}", json={**body, "expected_revision": 2}
        )
    ).status_code == 409
    assert not await created(single, rid)


@pytest.mark.parametrize(
    "case",
    [
        "preparing",
        "invalid_evidence",
        "blank_step",
        "wrong_key_payload",
        "expire_approved",
        "hash_corrupted",
    ],
)
async def test_approval_validation_and_preparing_gate(single, case):
    owner, _, _, rid, _, model, approval = await waiting(single)
    if case == "preparing":
        async with single.app.state.session_factory() as session, session.begin():
            row = await session.get(ApprovalRequest, UUID(approval["id"]))
            row.status = "preparing"
        assert (await decision(owner, approval)).status_code == 409
    elif case in {"invalid_evidence", "blank_step"}:
        payload = {
            **approval["payload"],
            **({"evidence_ids": ["E404"]} if case == "invalid_evidence" else {"steps": [" "]}),
        }
        response = await owner.patch(
            f"/api/v1/approvals/{approval['id']}", json={"expected_revision": 1, "payload": payload}
        )
        assert response.status_code == 422
    elif case == "wrong_key_payload":
        key = str(uuid4())
        assert (await decision(owner, approval, decide="reject", key=key)).status_code == 200
        assert (await decision(owner, approval, key=key)).status_code == 409
    else:
        assert (await decision(owner, approval)).status_code == 200
        async with single.app.state.session_factory() as session, session.begin():
            row = await session.get(ApprovalRequest, UUID(approval["id"]))
            if case == "expire_approved":
                row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            else:
                row.payload_hash = "0" * 64
        await run_job(single, rid, model=model, generation=2)
    assert not await created(single, rid)


async def test_issue_write_failure_rolls_back_issue_revision_audit_message_and_receipt(
    single, monkeypatch
):
    from devpilot.runs import events

    owner, _, _, rid, _, model, approval = await waiting(single)
    assert (await decision(owner, approval)).status_code == 200
    original = events.append_event

    def fail(session, run, kind, payload, **kwargs):
        if kind == "issue.created":
            raise RuntimeError("isolated pre-commit failure")
        original(session, run, kind, payload, **kwargs)

    monkeypatch.setattr(events, "append_event", fail)
    await run_job(single, rid, model=model, generation=2)
    assert not await created(single, rid)
    snapshot = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert snapshot["status"] == "failed" and snapshot["approval"]["status"] == "superseded"
    async with single.app.state.session_factory() as session:
        assert not await session.scalar(
            select(Message.id).where(Message.run_id == UUID(rid), Message.role == "assistant")
        )
    assert not any(x["type"] == "issue.created" for x in snapshot["events"])


@pytest.mark.parametrize("case", ["archive", "edit_changed", "source_corrupted"])
async def test_current_context_invalidation_is_persisted_and_never_queues_write(single, case):
    from devpilot.runs.models import Evidence

    owner, sid, _, rid, _, model, approval = await waiting(single)
    if case == "archive":
        assert (await decision(owner, approval)).status_code == 200
    async with single.app.state.session_factory() as session, session.begin():
        if case == "source_corrupted":
            evidence = await session.scalar(select(Evidence).where(Evidence.run_id == UUID(rid)))
            evidence.excerpt = "isolated corrupted evidence"
        else:
            space = await session.get(Space, UUID(sid))
            if case == "archive":
                space.archived_at = datetime.now(UTC)
            else:
                space.corpus_revision += 1
    if case == "archive":
        await run_job(single, rid, model=model, generation=2)
    elif case == "edit_changed":
        response = await owner.patch(
            f"/api/v1/approvals/{approval['id']}",
            json={"expected_revision": 1, "payload": approval["payload"]},
        )
        assert response.status_code == 409
    else:
        assert (await decision(owner, approval)).status_code == 409
    assert not await created(single, rid)
    async with single.app.state.session_factory() as session:
        row = await session.get(ApprovalRequest, UUID(approval["id"]))
        assert row.status == "superseded"


async def test_cancel_queued_without_approval_prevents_late_execution(single):
    owner, _, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    assert (await owner.post(f"/api/v1/runs/{rid}/cancel")).json()["status"] == "cancelled"
    model = ScriptedAgent(single.settings)
    await run_job(single, rid, model=model)
    assert model.calls == 0 and not await created(single, rid)


@pytest.mark.parametrize(
    "boundary",
    [
        "corpus_changed",
        "save_repeated",
        "wrong_group",
        "superseded_execution",
        "expired_before_pending",
    ],
)
async def test_draft_save_and_publication_boundaries(single, monkeypatch, boundary):
    from devpilot.runs import approvals
    from devpilot.runs.models import Run

    owner, sid, _, cid = await prepare(single)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    original_prepare, original_publish = approvals.prepare, approvals.publish_pending

    async def save(context, answer):
        if boundary == "corpus_changed":
            async with context.factory() as session, session.begin():
                space = await session.get(Space, UUID(sid))
                space.corpus_revision += 1
        group = await original_prepare(context, answer)
        if boundary == "save_repeated":
            assert await original_prepare(context, answer) == group
        return group

    async def publish(context, group):
        if boundary == "wrong_group":
            group = str(uuid4())
        if boundary in {"superseded_execution", "expired_before_pending"}:
            async with context.factory() as session, session.begin():
                if boundary == "superseded_execution":
                    run = await session.get(Run, context.run_id)
                    run.execution_generation += 1
                else:
                    approval = await approvals.current_approval(session, context.run_id)
                    approval.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await original_publish(context, group)

    monkeypatch.setattr(approvals, "prepare", save)
    monkeypatch.setattr(approvals, "publish_pending", publish)
    await run_job(single, rid, model=ScriptedAgent(single.settings))
    snapshot = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert snapshot["status"] == (
        "waiting_approval"
        if boundary == "save_repeated"
        else "running"
        if boundary == "superseded_execution"
        else "cancelled"
        if boundary == "expired_before_pending"
        else "failed"
    )
    assert not await created(single, rid)
    if boundary == "save_repeated":
        async with single.app.state.session_factory() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(ApprovalRequest)
                    .where(ApprovalRequest.run_id == UUID(rid))
                )
                == 1
            )
