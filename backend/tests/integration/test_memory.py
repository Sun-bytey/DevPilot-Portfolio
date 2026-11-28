import asyncio
import json
from uuid import UUID, uuid4

import pytest
from backend.tests.integration.test_rag import FixtureChat, create_run, run_job, setup
from backend.tests.integration.test_rag import rag as rag
from backend.tests.integration.test_single_agent import ScriptedAgent
from backend.tests.integration.test_single_agent import prepare as prepare_single
from backend.tests.integration.test_single_agent import single as single
from pydantic import SecretStr
from sqlalchemy import select, update

from devpilot.llm.models import ModelCall
from devpilot.llm.schemas import ChatResult
from devpilot.llm.usage import Usage
from devpilot.runs.models import Message, Run

pytestmark = pytest.mark.integration


class MemoryChat(FixtureChat):
    def __init__(self, settings, mode="valid"):
        settings = settings.model_copy(
            update={
                "llm_provider": "openai-compatible",
                "llm_base_url": "http://127.0.0.1:9",
                "llm_model": "s10a-deterministic-fixture",
                "llm_api_key": SecretStr("s10a-no-provider-calls"),
            }
        )
        super().__init__(settings, mode)
        self.requests = []

    async def complete(self, messages, **kwargs):
        name = kwargs["response_model"].__name__
        self.requests.append((name, messages))
        if name == "ConversationDigest":
            data = json.loads(messages[-1].content)
            value = {
                "summary": "继续核对v2.1领取接口的幂等条件。",
                "version_conditions": ["v2.1"],
                "unresolved_questions": ["确认相同请求键的回执。"],
                "evidence_ids": data["allowed_evidence_ids"][:2],
            }
        elif name == "MemoryProposals":
            if self.mode == "proposal_failure":
                raise TimeoutError("deterministic extraction failure")
            value = {"items": [{"kind": "preference", "content": "回答使用中文并列出验收步骤"}]}
        else:
            return await super().complete(messages, **kwargs)
        return ChatResult(
            content=json.dumps(value),
            structured=value,
            finish_reason="stop",
            usage=Usage(input_tokens=60, output_tokens=40, total_tokens=100),
        )


async def remember(owner, sid, content="回答使用中文并列出验收步骤", key=None):
    response = await owner.post(
        f"/api/v1/spaces/{sid}/memories",
        json={"content": content},
        headers={"Idempotency-Key": key or str(uuid4())},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def stored_context(rag, rid):
    async with rag.app.state.session_factory() as session:
        return (await session.get(Run, UUID(rid))).context_snapshot


async def test_manual_memory_is_private_revisioned_idempotent_and_safe(rag):
    owner = await rag.login("owner")
    sid = (await rag.space(owner))["id"]
    await rag.add(owner, sid, "member", "member")
    member = await rag.login("member")
    key = str(uuid4())
    item = await remember(owner, sid, key=key)
    assert (await remember(owner, sid, key=key))["id"] == item["id"]
    assert (await member.get(f"/api/v1/spaces/{sid}/memories")).json()["items"] == []
    assert (
        await member.patch(
            f"/api/v1/spaces/{sid}/memories/{item['id']}",
            json={"content": "越权修改", "expected_revision": 1},
        )
    ).status_code == 404
    other = (await rag.space(owner, "其他空间"))["id"]
    assert (await owner.get(f"/api/v1/spaces/{other}/memories")).json()["items"] == []
    assert (
        await owner.delete(f"/api/v1/spaces/{other}/memories/{item['id']}?expected_revision=1")
    ).status_code == 404
    endpoint = f"/api/v1/spaces/{sid}/memories/{item['id']}"
    edited = await owner.patch(
        endpoint, json={"content": "优先列出测试步骤", "expected_revision": 1}
    )
    assert edited.status_code == 200 and edited.json()["revision"] == 2
    assert (await owner.delete(endpoint + "?expected_revision=1")).status_code == 409
    assert (await owner.delete(endpoint + "?expected_revision=2")).json()["status"] == "deleted"
    assert (await owner.get(f"/api/v1/spaces/{sid}/memories")).json() == {
        "items": [],
        "memory_revision": 3,
        "next_cursor": None,
    }
    assert (
        await owner.post(
            f"/api/v1/spaces/{sid}/memories",
            json={"content": "请保存密码password=secret"},
            headers={"Idempotency-Key": str(uuid4())},
        )
    ).status_code == 422
    assert (
        await owner.post(
            f"/api/v1/spaces/{sid}/memories",
            json={"content": "中文", "user_id": str(rag.users["member"])},
            headers={"Idempotency-Key": str(uuid4())},
        )
    ).status_code == 422


async def test_candidates_require_confirmation_and_deleted_preferences_never_reenter(rag):
    owner, sid, _, cid = await setup(rag)
    model = MemoryChat(rag.settings)
    rid = (
        await create_run(
            owner, cid, input="请记住，以后使用中文回答并列出验收步骤。领取接口使用什么请求键？"
        )
    ).json()["id"]
    await run_job(rag, rid, model=model)
    candidates = (await owner.get(f"/api/v1/spaces/{sid}/memories")).json()["items"]
    assert len(candidates) == 1 and candidates[0]["status"] == "candidate"
    assert (await stored_context(rag, rid))["memories"] == []
    await run_job(rag, rid, model=model)
    assert sum(name == "MemoryProposals" for name, _ in model.requests) == 1
    item = candidates[0]
    endpoint = f"/api/v1/spaces/{sid}/memories/{item['id']}"
    confirmed = await owner.post(endpoint + "/confirm", json={"expected_revision": 1})
    assert confirmed.json()["status"] == "confirmed"
    next_id = (await create_run(owner, cid)).json()["id"]
    await run_job(rag, next_id, model=model)
    assert (await stored_context(rag, next_id))["memories"][0]["id"] == item["id"]
    assert (await owner.delete(endpoint + "?expected_revision=2")).status_code == 200
    async with rag.app.state.session_factory() as session, session.begin():
        assistant = await session.scalar(
            select(Message).where(Message.run_id == UUID(next_id), Message.role == "assistant")
        )
        assistant.content = "回答使用中文并列出验收步骤"
    last_id = (await create_run(owner, cid, input="本次请使用英文解释请求键。")).json()["id"]
    await run_job(rag, last_id, model=model)
    saved = await stored_context(rag, last_id)
    assert saved["memories"] == []
    assert "回答使用中文并列出验收步骤" not in json.dumps(saved, ensure_ascii=False)
    assert "以后使用中文" not in json.dumps(saved, ensure_ascii=False)
    assert (await owner.get(f"/api/v1/runs/{next_id}")).json()["status"] == "succeeded"


async def test_summary_preserves_ranges_versions_sources_and_charges_current_run(rag):
    owner, sid, uploaded, cid = await setup(rag)
    model = MemoryChat(rag.settings)
    for _ in range(8):
        rid = (await create_run(owner, cid)).json()["id"]
        await run_job(rag, rid, model=model)
    saved = await stored_context(rag, rid)
    assert len(saved["recent_messages"]) == 6
    assert saved["summary"]["version_conditions"] == ["v2.1"]
    detail = (await owner.get(f"/api/v1/conversations/{cid}")).json()
    assert detail["summary"]["version_conditions"] == ["v2.1"]
    assert detail["summary_source_manifest"]["through_message_id"]
    async with rag.app.state.session_factory() as session:
        calls = list(
            await session.scalars(
                select(ModelCall).where(
                    ModelCall.run_id == UUID(rid), ModelCall.purpose == "conversation_summary"
                )
            )
        )
        run = await session.get(Run, UUID(rid))
        assert len(calls) == 1 and calls[0].usage["total_tokens"] == 100
        assert run.usage_totals["model_requests"] == 1
        assert run.usage_totals["tokens"] == 100
    await remember(owner, sid)
    assert (await owner.get(f"/api/v1/conversations/{cid}")).json()["summary"] is None
    refreshed = (await create_run(owner, cid)).json()["id"]
    await run_job(rag, refreshed, model=model)
    assert (await owner.get(f"/api/v1/conversations/{cid}")).json()["summary"]
    assert (
        await owner.delete(
            f"/api/v1/spaces/{sid}/documents/{uploaded['document']['id']}",
            params={"expected_revision": 1},
        )
    ).status_code == 204
    assert (await owner.get(f"/api/v1/conversations/{cid}")).json()["summary"] is None
    last = (await create_run(owner, cid)).json()["id"]
    await run_job(rag, last, model=model)
    assert (await stored_context(rag, last))["source_run_ids"] == []


async def test_clear_context_blocks_active_run_preserves_history_and_is_idempotent(rag):
    owner, _, _, cid = await setup(rag)
    model = MemoryChat(rag.settings)
    rid = (await create_run(owner, cid)).json()["id"]
    endpoint = f"/api/v1/conversations/{cid}/clear-context"
    headers = {"Idempotency-Key": str(uuid4())}
    payload = {"expected_context_revision": 1}
    assert (await owner.post(endpoint, json=payload, headers=headers)).status_code == 409
    await run_job(rag, rid, model=model)
    assert (await owner.post(endpoint, json=payload, headers=headers)).json()[
        "context_revision"
    ] == 2
    assert (await owner.post(endpoint, json=payload, headers=headers)).json()[
        "context_revision"
    ] == 2
    assert len((await owner.get(f"/api/v1/conversations/{cid}")).json()["messages"]) == 2
    next_id = (await create_run(owner, cid)).json()["id"]
    await run_job(rag, next_id, model=model)
    saved = await stored_context(rag, next_id)
    assert saved["recent_messages"] == [] and saved["summary"] is None


async def test_candidate_failure_is_nonblocking_and_not_retried(rag):
    owner, sid, _, cid = await setup(rag)
    model = MemoryChat(rag.settings, "proposal_failure")
    rid = (await create_run(owner, cid, input="请记住以后使用中文回答。领取接口是什么？")).json()[
        "id"
    ]
    await run_job(rag, rid, model=model)
    snapshot = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert snapshot["status"] == "succeeded"
    assert any(event["type"] == "memory.proposal_failed" for event in snapshot["events"])
    assert sum(name == "MemoryProposals" for name, _ in model.requests) == 1
    assert (await owner.get(f"/api/v1/spaces/{sid}/memories")).json()["items"] == []


async def test_memory_change_during_model_call_blocks_old_context_commit(rag):
    owner, sid, _, cid = await setup(rag)
    item = await remember(owner, sid)
    model = MemoryChat(rag.settings, "pause")
    rid = (await create_run(owner, cid)).json()["id"]
    task = asyncio.create_task(run_job(rag, rid, model=model))
    try:
        await asyncio.wait_for(model.entered.wait(), 15)
        assert (
            await owner.delete(f"/api/v1/spaces/{sid}/memories/{item['id']}?expected_revision=1")
        ).status_code == 200
    finally:
        model.release.set()
        await task
    snapshot = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert snapshot["status"] == "failed" and snapshot["error"] == "CONTEXT_CHANGED"
    async with rag.app.state.session_factory() as session:
        assert not await session.scalar(
            select(Message.id).where(Message.run_id == UUID(rid), Message.role == "assistant")
        )


async def test_single_agent_context_and_waiting_approval_invalidation(single):
    owner, sid, _, cid = await prepare_single(single)
    item = await remember(owner, sid)
    rid = (await create_run(owner, cid, agent_mode="single")).json()["id"]
    await run_job(single, rid, model=ScriptedAgent(single.settings))
    saved = await stored_context(single, rid)
    assert saved["memories"][0]["id"] == item["id"]
    waiting = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert waiting["status"] == "waiting_approval" and waiting["approval"]["can_decide"]
    assert (
        await owner.delete(f"/api/v1/spaces/{sid}/memories/{item['id']}?expected_revision=1")
    ).status_code == 200
    changed = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert changed["context_changed"] and not changed["approval"]["can_decide"]
    approval = waiting["approval"]
    decision = await owner.post(
        f"/api/v1/approvals/{approval['id']}/decision",
        json={
            "decision": "approve",
            "expected_revision": approval["draft_revision"],
            "payload_hash": approval["payload_hash"],
        },
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert decision.status_code == 409 and decision.json()["error"]["code"] == "CONTEXT_CHANGED"


async def test_memory_pagination_rejection_and_revocation_are_scoped(rag):
    owner = await rag.login("owner")
    sid = (await rag.space(owner))["id"]
    await remember(owner, sid, "偏好甲")
    await remember(owner, sid, "偏好乙")
    first = (await owner.get(f"/api/v1/spaces/{sid}/memories?limit=1")).json()
    second = (
        await owner.get(
            f"/api/v1/spaces/{sid}/memories", params={"limit": 1, "cursor": first["next_cursor"]}
        )
    ).json()
    assert first["items"][0]["id"] != second["items"][0]["id"] and second["next_cursor"] is None
    item = first["items"][0]
    assert (
        await owner.post(
            f"/api/v1/spaces/{sid}/memories/{item['id']}/confirm", json={"expected_revision": 1}
        )
    ).status_code == 409
    membership = await rag.add(owner, sid, "viewer", "viewer")
    viewer = await rag.login("viewer")
    private = await remember(viewer, sid, "只读成员自己的偏好")
    assert (await owner.get(f"/api/v1/spaces/{sid}/memories")).json()["items"] == [
        item,
        second["items"][0],
    ]
    assert (
        await owner.delete(
            f"/api/v1/spaces/{sid}/members/{rag.users['viewer']}",
            params={"expected_revision": membership["revision"]},
        )
    ).status_code == 204
    assert (await viewer.get(f"/api/v1/spaces/{sid}/memories")).status_code == 404
    assert (
        await viewer.delete(f"/api/v1/spaces/{sid}/memories/{private['id']}?expected_revision=1")
    ).status_code == 404


async def test_archived_space_and_deleted_idempotency_replay_do_not_write(rag):
    owner = await rag.login("owner")
    space = await rag.space(owner)
    sid, key = space["id"], str(uuid4())
    item = await remember(owner, sid, key=key)
    assert (
        await owner.delete(f"/api/v1/spaces/{sid}/memories/{item['id']}?expected_revision=1")
    ).status_code == 200
    replay = await owner.post(
        f"/api/v1/spaces/{sid}/memories",
        json={"content": "回答使用中文并列出验收步骤"},
        headers={"Idempotency-Key": key},
    )
    assert replay.status_code == 404
    item = await remember(owner, sid, "保留只读偏好")
    archived = await owner.post(
        f"/api/v1/spaces/{sid}/archive",
        json={"expected_revision": space["revision"]},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert archived.status_code == 200
    assert (
        await owner.post(
            f"/api/v1/spaces/{sid}/memories",
            json={"content": "归档后新增"},
            headers={"Idempotency-Key": str(uuid4())},
        )
    ).status_code == 409
    assert (
        await owner.patch(
            f"/api/v1/spaces/{sid}/memories/{item['id']}",
            json={"content": "归档后修改", "expected_revision": 1},
        )
    ).status_code == 409


async def test_duplicate_candidates_are_deduplicated_and_rejected_items_stay_deleted(rag):
    class Duplicates(MemoryChat):
        async def complete(self, messages, **kwargs):
            if kwargs["response_model"].__name__ == "MemoryProposals":
                value = {
                    "items": [
                        {"content": "回答先列出验收步骤"},
                        {"content": "回答采用简短结论"},
                        {"content": "回答先列出验收步骤"},
                    ]
                }
                return ChatResult(content=json.dumps(value), structured=value, finish_reason="stop")
            return await super().complete(messages, **kwargs)

    owner, sid, _, cid = await setup(rag)
    rid = (
        await create_run(
            owner, cid, input="请记住以后先列出验收步骤并使用简短结论。领取接口是什么？"
        )
    ).json()["id"]
    await run_job(rag, rid, model=Duplicates(rag.settings))
    items = (await owner.get(f"/api/v1/spaces/{sid}/memories")).json()["items"]
    assert len(items) == 2
    one, two = items
    conflict = await owner.patch(
        f"/api/v1/spaces/{sid}/memories/{one['id']}",
        json={"content": two["content"], "expected_revision": 1},
    )
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "MEMORY_CONFLICT"
    assert (
        await owner.delete(f"/api/v1/spaces/{sid}/memories/{one['id']}?expected_revision=1")
    ).status_code == 200
    assert (
        await owner.post(
            f"/api/v1/spaces/{sid}/memories/{one['id']}/confirm", json={"expected_revision": 2}
        )
    ).status_code == 404
    assert (
        await owner.post(
            f"/api/v1/spaces/{sid}/memories/{two['id']}/confirm", json={"expected_revision": 1}
        )
    ).json()["status"] == "confirmed"


async def test_unchanged_summary_range_reuses_digest_without_an_extra_model_call(rag):
    owner, _, _, cid = await setup(rag)
    model = MemoryChat(rag.settings)
    for _ in range(8):
        rid = (await create_run(owner, cid)).json()["id"]
        await run_job(rag, rid, model=model)
    preference = (await create_run(owner, cid, input="请记住以后使用中文回答。")).json()["id"]
    await run_job(rag, preference, model=model)
    before = await stored_context(rag, preference)
    rid = (await create_run(owner, cid)).json()["id"]
    await run_job(rag, rid, model=model)
    after = await stored_context(rag, rid)
    assert (
        before["through_message_id"] == after["through_message_id"]
        and before["summary"] == after["summary"]
    )
    async with rag.app.state.session_factory() as session:
        assert not await session.scalar(
            select(ModelCall.id).where(
                ModelCall.run_id == UUID(rid), ModelCall.purpose == "conversation_summary"
            )
        )


async def test_untrusted_summary_sources_and_oversized_history_fail_closed(rag):
    class BadSummary(MemoryChat):
        async def complete(self, messages, **kwargs):
            result = await super().complete(messages, **kwargs)
            if kwargs["response_model"].__name__ == "ConversationDigest":
                result.structured["evidence_ids"] = [str(uuid4())]
            return result

    owner, _, _, cid = await setup(rag)
    model = BadSummary(rag.settings)
    for _ in range(8):
        rid = (await create_run(owner, cid)).json()["id"]
        await run_job(rag, rid, model=model)
    result = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert result["status"] == "failed" and result["error"] == "INVALID_CITATION"
    async with rag.app.state.session_factory() as session, session.begin():
        assert not await session.scalar(
            select(Message.id).where(Message.run_id == UUID(rid), Message.role == "assistant")
        )
        await session.execute(
            update(Message)
            .where(Message.conversation_id == UUID(cid), Message.role == "user")
            .values(content="核对接口的版本条件" * 160)
        )
    rid = (await create_run(owner, cid)).json()["id"]
    before = len(model.requests)
    await run_job(rag, rid, model=model)
    result = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert result["status"] == "failed" and result["error"] == "CONTEXT_TOO_LONG"
    assert len(model.requests) == before
