import asyncio
import importlib
import json
import os
import signal
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from backend.tests.integration.test_knowledge import upload
from backend.tests.integration.test_rag import create_run, run_job
from backend.tests.integration.test_single_agent import ScriptedAgent
from mcp.shared.exceptions import McpError
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy import func, select, text

from devpilot.agent.context import RunExecutionContext
from devpilot.agent.tools.registry import SCHEMAS, execute
from devpilot.auth.dependencies import resolve_actor
from devpilot.errors import AppError
from devpilot.issues.models import Issue
from devpilot.jobs.models import Job
from devpilot.jobs.service import lock_key
from devpilot.knowledge.indexing import execute_index
from devpilot.llm.client import ChatClient
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.llm.schemas import ToolCall
from devpilot.mcp.client import connect
from devpilot.mcp.context import READ_TOOLS, WRITE_TOOL
from devpilot.runs.models import Message, Run, ToolObservation
from devpilot.runs.process_lock import ProcessLock
from devpilot.runs.schemas import AnalysisResult, IssueDraft

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def subprocess_coverage(monkeypatch):
    if os.environ.get("DEVPILOT_MCP_COVERAGE") == "1":
        from coverage import Coverage

        from devpilot.mcp import client

        measurement = Coverage.current()
        assert measurement is not None
        importlib.import_module("devpilot.mcp.server")
        original = client.StdioServerParameters

        def parameters(**kwargs):
            value = original(**kwargs)
            value.args = ["-m", "backend.tests.mcp_coverage_process"]
            value.env["DEVPILOT_TEST_COVERAGE_FILE"] = measurement.config.data_file
            return value

        monkeypatch.setattr(client, "StdioServerParameters", parameters)


@pytest.fixture
async def seeded(harness):
    settings = harness.settings.model_copy(
        update={
            "llm_provider": "openai-compatible",
            "llm_base_url": "http://127.0.0.1:9",
            "llm_model": "s10b-deterministic-fixture",
            "llm_api_key": SecretStr("s10b-no-provider-calls"),
            "llm_max_retries": 0,
        }
    )
    harness.settings = harness.app.state.settings = settings
    owner = await harness.login("owner")
    sid = (await harness.space(owner, "S10B MCP隔离测试"))["id"]
    source = await upload(
        owner,
        sid,
        data=(
            "# 领取接口\n\nDemoShop v2.1 的领取请求携带 Idempotency-Key，"
            "键保存24小时，相同键同载荷返回原回执。\n"
        ).encode(),
        versions='["v2.1"]',
    )
    assert source.status_code == 202
    embedding = EmbeddingClient(settings)
    await execute_index(UUID(source.json()["job_id"]), 1, settings, embedding)
    issue = await owner.post(
        f"/api/v1/spaces/{sid}/issues",
        json={
            "title": "领取接口的幂等回执核验",
            "description": "自编模拟资料的重复请求验证。",
            "reproduction_steps": ["同键重发一次"],
            "acceptance_criteria": ["返回原回执"],
        },
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert issue.status_code == 201
    conversation = await owner.post(
        f"/api/v1/spaces/{sid}/conversations",
        json={"title": "MCP读取与批准"},
        headers={"Idempotency-Key": str(uuid4())},
    )
    return SimpleNamespace(
        harness=harness,
        owner=owner,
        sid=sid,
        source=source.json(),
        issue=issue.json(),
        cid=conversation.json()["id"],
        settings=settings,
        embedding=embedding,
    )


@pytest.fixture
async def rpc(seeded):
    seed = seeded
    rid = (await create_run(seed.owner, seed.cid, agent_mode="single")).json()["id"]
    factory = seed.harness.app.state.session_factory
    async with factory() as session, session.begin():
        run = await session.get(Run, UUID(rid))
        job = await session.scalar(select(Job).where(Job.resource_id == run.id))
        run.status = job.status = "running"
        run.execution_generation = job.execution_generation = 1
        actor, _ = await resolve_actor(session, run.owner_id, run.space_id)
        manifest, configuration, jid = run.corpus_manifest, run.config_snapshot, job.id
    redis = Redis.from_url(seed.settings.redis_url.get_secret_value())
    chat = ChatClient(seed.settings)
    process = ProcessLock(seed.settings, UUID(rid))
    assert process.acquire()
    async with seed.harness.app.state.engine.connect() as lease:
        await lease.execute(text("SELECT pg_advisory_lock(:key)"), {"key": lock_key(UUID(rid))})
        await lease.commit()
        context = RunExecutionContext(
            factory,
            seed.settings,
            actor,
            UUID(rid),
            jid,
            1,
            1,
            lease,
            asyncio.Lock(),
            chat,
            seed.embedding,
            redis,
            manifest,
            configuration,
        )
        try:
            yield SimpleNamespace(**vars(seed), context=context, rid=rid, process=process)
        finally:
            process.close()
            await lease.execute(
                text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key(UUID(rid))}
            )
            await lease.commit()
    await chat.aclose()
    await redis.aclose()


@pytest.mark.parametrize("name", READ_TOOLS)
async def test_real_initialize_discovery_and_service_parity(rpc, name):
    source = rpc.source
    args = {
        "search_knowledge": {"query": "领取幂等回执", "top_k": 1},
        "read_document_excerpt": {
            "version_id": source["version"]["id"],
            "locator": {"kind": "markdown", "line_start": 3, "line_end": 3},
        },
        "search_issues": {"query": "领取", "limit": 2},
        "get_issue": {"issue_id": rpc.issue["id"]},
    }[name]
    if name == "read_document_excerpt":
        from devpilot.knowledge.models import Chunk

        async with rpc.context.factory() as session:
            chunk = await session.scalar(select(Chunk))
            args["locator"] = chunk.locator
    checked = SCHEMAS[name].model_validate_json(json.dumps(args))
    direct = (await execute(rpc.context, name, checked)).model_dump(mode="json")
    async with connect(rpc.context) as peer:
        listed = await peer.session.list_tools()
        assert {tool.name for tool in listed.tools} == set(READ_TOOLS)
        assert all(tool.outputSchema and tool.annotations.readOnlyHint for tool in listed.tools)
        remote = (
            await peer.invoke(ToolCall(id="parity-" + name, name=name, arguments=args))
        ).model_dump(mode="json")
        pid = peer.pid
        assert pid != os.getpid()
        if name == "get_issue":
            direct["data"].pop("observed_at")
            remote["data"].pop("observed_at")
        assert remote == direct
    assert not alive(pid)
    assert await rpc.context.authorize()


def alive(pid):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


async def test_stdio_schema_scope_and_duplicate_call_id(rpc):
    async with connect(rpc.context) as peer:
        bad = await peer.session.call_tool(
            "get_issue", {"issue_id": rpc.issue["id"], "actor_id": str(uuid4())}
        )
        assert bad.isError and bad.structuredContent["error"]["code"] == "TOOL_ARGUMENT_INVALID"
        forbidden = await peer.session.call_tool(
            WRITE_TOOL, {"approval_id": str(uuid4()), "payload_hash": "0" * 64}
        )
        assert (
            forbidden.isError and forbidden.structuredContent["error"]["code"] == "TOOL_NOT_ALLOWED"
        )
        first = await peer.invoke(
            ToolCall(id="repeat-call", name="get_issue", arguments={"issue_id": rpc.issue["id"]})
        )
        repeated = await peer.invoke(
            ToolCall(id="repeat-call", name="get_issue", arguments={"issue_id": rpc.issue["id"]})
        )
        assert repeated == first
        with pytest.raises(AppError) as error:
            await peer.invoke(
                ToolCall(id="repeat-call", name="get_issue", arguments={"issue_id": str(uuid4())})
            )
        assert error.value.code == "INVALID_TOOL_CALL"
    async with rpc.context.factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ToolObservation)
                .where(
                    ToolObservation.run_id == UUID(rpc.rid),
                    ToolObservation.call_id == "repeat-call",
                )
            )
            == 1
        )


async def test_child_lock_prevents_takeover_until_stdio_exit(rpc):
    async with connect(rpc.context) as peer:
        rpc.process.close()
        contender = ProcessLock(rpc.settings, UUID(rpc.rid))
        assert not contender.acquire()
        contender.close()
        assert alive(peer.pid)
    assert rpc.process.acquire()


async def test_parent_lease_loss_and_generation_change_fail_closed(rpc):
    async with connect(rpc.context) as peer:
        await rpc.context.lease.execute(
            text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key(UUID(rpc.rid))}
        )
        await rpc.context.lease.commit()
        with pytest.raises(AppError) as error:
            await peer.invoke(
                ToolCall(
                    id="lost-parent", name="get_issue", arguments={"issue_id": rpc.issue["id"]}
                )
            )
        assert error.value.code == "EXECUTION_SUPERSEDED"


async def test_production_runner_uses_stdio_and_approved_write_once(seeded, caplog):
    caplog.set_level("INFO", logger="devpilot.mcp.client")
    seed = seeded
    rid = (await create_run(seed.owner, seed.cid, agent_mode="single")).json()["id"]
    model = ScriptedAgent(seed.settings)
    seed.harness.app.state.embedding_client = seed.embedding
    await run_job(seed.harness, rid, model=model)
    waiting = (await seed.owner.get(f"/api/v1/runs/{rid}")).json()
    assert waiting["status"] == "waiting_approval", waiting
    calls_before = model.calls
    approval = waiting["approval"]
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
    await run_job(seed.harness, rid, model=model, generation=2)
    final = (await seed.owner.get(f"/api/v1/runs/{rid}")).json()
    assert final["status"] == "succeeded" and final["result"]["issue_receipt"]
    assert model.calls == calls_before
    await run_job(seed.harness, rid, model=model, generation=2)
    async with seed.harness.app.state.session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Issue)
                .where(Issue.source_approval_id == UUID(approval["id"]))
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
    processes = [
        record.fields["pid"]
        for record in caplog.records
        if record.getMessage() == "mcp_session_opened"
    ]
    assert len(processes) >= 4 and all(not alive(pid) for pid in processes)


@pytest.mark.parametrize(
    "mode", ["actor", "space", "run", "job", "dispatch", "execution", "expired", "signature"]
)
async def test_real_server_rejects_invalid_signed_context_before_tools(rpc, monkeypatch, mode):
    from devpilot.mcp import client

    original = client.sign
    observed = []

    def altered(claims, key):
        changes = {
            "actor": {"actor_id": uuid4()},
            "space": {"space_id": uuid4()},
            "run": {"run_id": uuid4()},
            "job": {"job_id": uuid4()},
            "dispatch": {"dispatch_generation": 2},
            "execution": {"execution_generation": 2},
            "expired": {"issued_at": claims.issued_at - 901, "expires_at": claims.issued_at - 1},
            "signature": {},
        }[mode]
        token = original(
            claims.model_copy(update=changes),
            b"wrong-signing-key-with-32-bytes!!" if mode == "signature" else key,
        )
        observed.append(token)
        return token

    monkeypatch.setattr(client, "sign", altered)
    with pytest.raises(AppError) as error:
        async with connect(rpc.context):
            pytest.fail("Invalid context initialized a tool session")
    assert error.value.code == "MCP_TRANSPORT_LOST"
    async with rpc.context.factory() as session:
        assert not await session.scalar(
            select(ToolObservation.id).where(ToolObservation.run_id == UUID(rpc.rid))
        )
    from devpilot.config import PROJECT_ROOT

    for path in (PROJECT_ROOT / "var/logs").glob(f"mcp-{rpc.rid}-*.log"):
        assert all(token not in path.read_text("utf-8") for token in observed)


async def test_revocation_and_foreign_issue_are_rechecked_on_each_call(rpc):
    other = (await rpc.harness.space(rpc.owner, "外部空间"))["id"]
    foreign = await rpc.owner.post(
        f"/api/v1/spaces/{other}/issues",
        json={
            "title": "外部空间不可读取的工单",
            "description": "私有范围",
            "reproduction_steps": ["测试"],
            "acceptance_criteria": ["不可跨空间读取"],
        },
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert foreign.status_code == 201
    async with connect(rpc.context) as peer:
        with pytest.raises(AppError) as error:
            await peer.invoke(
                ToolCall(
                    id="foreign", name="get_issue", arguments={"issue_id": foreign.json()["id"]}
                )
            )
        assert error.value.status_code == 404
        await rpc.harness.add(rpc.owner, rpc.sid, "maintainer", "maintainer")
        space = (await rpc.owner.get(f"/api/v1/spaces/{rpc.sid}")).json()
        transfer = await rpc.owner.post(
            f"/api/v1/spaces/{rpc.sid}/transfer-owner",
            json={
                "target_user_id": str(rpc.harness.users["maintainer"]),
                "expected_revision": space["revision"],
            },
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert transfer.status_code == 200
        new_owner = await rpc.harness.login("maintainer")
        members = (await new_owner.get(f"/api/v1/spaces/{rpc.sid}/members")).json()["items"]
        member = next(
            item for item in members if item["user_id"] == str(rpc.harness.users["owner"])
        )
        removed = await new_owner.delete(
            f"/api/v1/spaces/{rpc.sid}/members/{member['user_id']}",
            params={"expected_revision": member["revision"]},
        )
        assert removed.status_code == 204
        with pytest.raises(AppError) as error:
            await peer.invoke(
                ToolCall(id="revoked", name="get_issue", arguments={"issue_id": rpc.issue["id"]})
            )
        assert error.value.status_code == 404


async def test_read_timeout_and_owned_child_exit_are_cleaned(rpc):
    async with connect(rpc.context) as peer:
        pid = peer.pid
        async with rpc.context.factory() as session, session.begin():
            await session.scalar(select(Run).where(Run.id == UUID(rpc.rid)).with_for_update())
            with pytest.raises(McpError):
                await peer.session.call_tool(
                    "get_issue",
                    {"issue_id": rpc.issue["id"]},
                    read_timeout_seconds=timedelta(milliseconds=100),
                )
    assert not alive(pid)
    with pytest.raises(AppError) as error:
        async with connect(rpc.context) as peer:
            pid = peer.pid
            os.kill(pid, signal.SIGTERM)
            await peer.invoke(
                ToolCall(
                    id="owned-child-exit", name="get_issue", arguments={"issue_id": rpc.issue["id"]}
                )
            )
    assert error.value.code == "MCP_TRANSPORT_LOST" and not alive(pid)


async def test_write_session_is_bound_and_duplicate_write_returns_one_receipt(rpc):
    from devpilot.issues.service import create_from_approval
    from devpilot.runs.approvals import current_approval, prepare

    async with connect(rpc.context) as peer:
        read = await peer.invoke(
            ToolCall(id="write-source", name="get_issue", arguments={"issue_id": rpc.issue["id"]})
        )
    draft = IssueDraft(
        title="MCP批准后的幂等回执验证",
        description="自编验证任务",
        steps=["同键重复发送"],
        criteria=["只创建一张工单"],
        priority="medium",
        evidence_ids=read.evidence_ids,
    )
    group = await prepare(
        rpc.context, AnalysisResult(status="answered", summary="拟定验证草稿", issue_draft=draft)
    )
    async with rpc.context.factory() as session, session.begin():
        approval = await current_approval(session, UUID(rpc.rid))
        approval.status, approval.approved_by, approval.decision_at = (
            "approved",
            rpc.context.actor.user_id,
            datetime.now(UTC),
        )
        aid, digest = approval.id, approval.payload_hash
    with pytest.raises(AppError) as error:
        await create_from_approval(
            rpc.context, group, approval_id=uuid4(), approved_payload_hash=digest
        )
    assert error.value.code == "MCP_APPROVAL_SCOPE_INVALID"
    async with connect(rpc.context, write=True) as peer:
        listed = await peer.session.list_tools()
        assert [tool.name for tool in listed.tools] == [WRITE_TOOL]
        bad = await peer.session.call_tool(
            WRITE_TOOL, {"approval_id": str(aid), "payload_hash": "0" * 64}
        )
        assert (
            bad.isError and bad.structuredContent["error"]["code"] == "MCP_APPROVAL_SCOPE_INVALID"
        )
        denied = await peer.session.call_tool("get_issue", {"issue_id": rpc.issue["id"]})
        assert denied.isError and denied.structuredContent["error"]["code"] == "TOOL_NOT_ALLOWED"
        first = await peer.create_approved_issue()
        assert await peer.create_approved_issue() == first
    async with rpc.context.factory() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(Issue).where(Issue.source_approval_id == aid)
            )
            == 1
        )
        issue = await session.get(Issue, UUID(first["issue_id"]))
        assert issue.title == draft.title and issue.acceptance_criteria == draft.criteria


@pytest.mark.parametrize("change", ["generation", "cancelled", "source_deleted"])
async def test_live_session_rechecks_execution_and_document_changes(rpc, change):
    async with connect(rpc.context) as peer:
        found = await peer.invoke(
            ToolCall(id="before-change", name="search_knowledge", arguments={"query": "领取"})
        )
        assert found.evidence_ids
        if change == "source_deleted":
            response = await rpc.owner.delete(
                f"/api/v1/spaces/{rpc.sid}/documents/{rpc.source['document']['id']}"
                "?expected_revision=1"
            )
            assert response.status_code == 204
        else:
            async with rpc.context.factory() as session, session.begin():
                run = await session.get(Run, UUID(rpc.rid))
                job = await session.get(Job, rpc.context.job_id)
                if change == "generation":
                    run.execution_generation = job.execution_generation = 2
                else:
                    run.status = job.status = "cancelled"
        with pytest.raises(AppError) as error:
            await peer.invoke(
                ToolCall(
                    id="after-change", name="get_issue", arguments={"issue_id": rpc.issue["id"]}
                )
            )
        assert error.value.code == (
            "SOURCE_UNAVAILABLE" if change == "source_deleted" else "EXECUTION_SUPERSEDED"
        )
        pid = peer.pid
    assert not alive(pid)


async def test_parent_task_cancellation_closes_owned_stdio_child(rpc):
    opened = asyncio.Event()
    processes = []

    async def wait():
        async with connect(rpc.context) as peer:
            processes.append(peer.pid)
            opened.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(wait())
    try:
        await asyncio.wait_for(opened.wait(), 15)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert processes and all(not alive(pid) for pid in processes)
    companion = ProcessLock(rpc.settings, UUID(rpc.rid), child=True)
    assert companion.acquire()
    companion.close()
