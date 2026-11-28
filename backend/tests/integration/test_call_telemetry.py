import asyncio
import json
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from backend.tests.integration.test_rag import rag as rag
from pydantic import SecretStr

from devpilot.llm import metering
from devpilot.llm.client import ChatClient, ModelError
from devpilot.llm.ledger import recorded_completion
from devpilot.llm.models import ModelCall
from devpilot.llm.schemas import ChatMessage

pytestmark = pytest.mark.integration


async def new_run(harness):
    owner = await harness.login("owner")
    sid = (await harness.space(owner))["id"]
    response = await owner.post(
        f"/api/v1/spaces/{sid}/conversations",
        json={"title": "计量核验"},
        headers={"Idempotency-Key": str(uuid4())},
    )
    cid = response.json()["id"]
    response = await owner.post(
        f"/api/v1/conversations/{cid}/runs",
        json={"input": "计量核验"},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 202
    return owner, sid, response.json()["id"]


def settings_for(harness, **updates):
    return harness.settings.model_copy(
        update={
            "llm_provider": "deepseek",
            "llm_model": "deepseek-flash",
            "llm_base_url": "https://api.deepseek.com",
            "llm_api_key": SecretStr("private-test-key-not-a-real-provider-key"),
            "llm_max_retries": 1,
            "price_table_path": None,
            **updates,
        }
    )


def reply(request_id="request-fixture", content="计量核验通过"):
    return httpx.Response(
        200,
        headers={"x-request-id": request_id},
        json={
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 10,
                "total_tokens": 110,
                "prompt_cache_hit_tokens": 20,
            },
        },
    )


async def complete(harness, settings, client, rid, **kwargs):
    return await recorded_completion(
        harness.app.state.session_factory,
        settings,
        client,
        [ChatMessage(role="user", content="private prompt body never returned by telemetry")],
        None,
        purpose="conversation_summary",
        prompt_version="summary.fixture",
        run_id=UUID(rid),
        **kwargs,
    )


async def test_retry_keeps_unknown_failure_and_known_success_with_owner_boundaries(harness):
    owner, sid, rid = await new_run(harness)
    calls = 0

    async def transport(request):
        nonlocal calls
        calls += 1
        return httpx.Response(503, headers={"retry-after": "0"}) if calls == 1 else reply()

    settings = settings_for(harness)
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        await complete(harness, settings, ChatClient(settings, http_client=http), rid)
    response = await owner.get(f"/api/v1/runs/{rid}/telemetry")
    assert response.status_code == 200
    data = response.json()
    assert data["summary"]["recorded_attempts"] == calls == 2
    assert data["summary"]["cost_estimate"] is None
    assert data["summary"]["known_cost_subtotal"] == "0.000240800000"
    item = data["model_calls"][0]
    assert [attempt["outcome"] for attempt in item["attempts"]] == ["http_error", "success"]
    assert item["attempts"][0]["unknown_reason"] == "MISSING_USAGE"
    assert item["attempts"][1]["provider_request_id"] == "request-fixture"
    assert "private prompt body" not in response.text and "private-test-key" not in response.text
    assert "request_hash" not in response.text and "base_url" not in response.text
    member = await harness.login("member")
    await harness.add(owner, sid, "member", "member")
    assert (await member.get(f"/api/v1/runs/{rid}/telemetry")).status_code == 404
    outsider = await harness.login("outsider")
    assert (await outsider.get(f"/api/v1/runs/{rid}/telemetry")).status_code == 404
    revision = (await owner.get(f"/api/v1/spaces/{sid}")).json()["revision"]
    transferred = await owner.post(
        f"/api/v1/spaces/{sid}/transfer-owner",
        json={"target_user_id": str(harness.users["member"]), "expected_revision": revision},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert transferred.status_code == 200
    members = (await member.get(f"/api/v1/spaces/{sid}/members")).json()["items"]
    previous = next(item for item in members if item["user_id"] == str(harness.users["owner"]))
    assert (
        await member.delete(
            f"/api/v1/spaces/{sid}/members/{harness.users['owner']}",
            params={"expected_revision": previous["revision"]},
        )
    ).status_code == 204
    assert (await owner.get(f"/api/v1/runs/{rid}/telemetry")).status_code in {403, 404}


async def test_cancelled_http_attempt_is_persisted_before_response_and_never_zero(harness):
    owner, _, rid = await new_run(harness)
    started = asyncio.Event()

    async def transport(request):
        started.set()
        await asyncio.Event().wait()

    settings = settings_for(harness)
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        task = asyncio.create_task(
            complete(harness, settings, ChatClient(settings, http_client=http), rid)
        )
        await asyncio.wait_for(started.wait(), 5)
        live = (await owner.get(f"/api/v1/runs/{rid}/telemetry")).json()["model_calls"][0]
        assert live["status"] == "running" and live["attempts"][0]["outcome"] == "pending"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    final = (await owner.get(f"/api/v1/runs/{rid}/telemetry")).json()
    item = final["model_calls"][0]
    assert item["status"] == "failed" and item["attempts"][0]["outcome"] == "cancelled"
    assert final["summary"]["cost_estimate"] is None


async def test_price_snapshot_is_stable_after_config_changes_and_legacy_stays_unknown(
    harness, tmp_path
):
    owner, _, rid = await new_run(harness)
    table = json.loads(Path(metering.__file__).with_name("prices.v1.json").read_text("utf-8"))
    path = tmp_path / "prices.json"
    path.write_text(json.dumps(table), encoding="utf-8")
    settings = settings_for(harness, price_table_path=path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: reply())) as http:
        await complete(harness, settings, ChatClient(settings, http_client=http), rid)
        table["version"], table["entries"][0]["output"] = "changed.fixture", "80"
        path.write_text(json.dumps(table), encoding="utf-8")
        await complete(harness, settings, ChatClient(settings, http_client=http), rid)
    async with harness.app.state.session_factory() as session, session.begin():
        session.add(
            ModelCall(
                run_id=UUID(rid),
                purpose="legacy",
                model="deepseek-flash",
                embedding_profile="old",
                request_hash="0" * 64,
                status="succeeded",
                usage={},
            )
        )
    data = (await owner.get(f"/api/v1/runs/{rid}/telemetry")).json()
    first, second, legacy = data["model_calls"]
    assert first["price"]["version"] != second["price"]["version"]
    assert (
        first["cost_estimate"] == "0.000240800000" and second["cost_estimate"] == "0.000960800000"
    )
    assert legacy["cost_estimate"] is None and legacy["unknown_reason"] == "LEGACY_METERING"
    assert (
        data["summary"]["known_cost_subtotal"] == "0.001201600000"
        and data["summary"]["cost_estimate"] is None
    )


async def test_parallel_model_observers_and_specialist_costs_do_not_cross_calls(harness):
    owner, _, rid = await new_run(harness)
    arrived, both = 0, asyncio.Event()

    async def transport(request):
        nonlocal arrived
        arrived += 1
        number = arrived
        if arrived == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 5)
        return reply(f"parallel-{number}")

    settings = settings_for(harness)
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        client = ChatClient(settings, http_client=http)
        await asyncio.gather(
            *(
                complete(harness, settings, client, rid, specialist=role)
                for role in ("research", "analysis")
            )
        )
    data = (await owner.get(f"/api/v1/runs/{rid}/telemetry")).json()
    assert {call["specialist"] for call in data["model_calls"]} == {"research", "analysis"}
    assert len({call["attempts"][0]["provider_request_id"] for call in data["model_calls"]}) == 2
    assert all(len(call["attempts"]) == 1 for call in data["model_calls"])
    assert data["summary"]["cost_estimate"] == "0.000481600000"


async def test_schema_error_with_usage_retains_real_cost(harness):
    from devpilot.runs.schemas import IssueDraft

    owner, _, rid = await new_run(harness)
    settings = settings_for(harness)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: reply(content="{}"))
    ) as http:
        with pytest.raises(ModelError):
            await recorded_completion(
                harness.app.state.session_factory,
                settings,
                ChatClient(settings, http_client=http),
                [ChatMessage(role="user", content="JSON")],
                IssueDraft,
                purpose="multi_draft",
                prompt_version="draft.fixture",
                run_id=UUID(rid),
            )
    data = (await owner.get(f"/api/v1/runs/{rid}/telemetry")).json()
    assert data["model_calls"][0]["attempts"][0]["outcome"] == "schema_error"
    assert data["summary"]["cost_estimate"] == "0.000240800000"


async def test_index_cost_is_separate_and_deleted_source_hides_tool_payloads(rag):
    from backend.tests.integration.test_rag import create_run, run_job, setup

    owner, sid, uploaded, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    await run_job(rag, rid)
    data = (await owner.get(f"/api/v1/runs/{rid}/telemetry")).json()
    assert (
        data["indexing"]["call_count"] > 0 and data["indexing"]["cost_estimate"] == "0.000000000000"
    )
    assert (
        data["indexing"]["call_count"] + data["summary"]["call_count"]
        > data["summary"]["call_count"]
    )
    assert data["visible_index_versions"] == 1
    async with rag.app.state.session_factory() as session, session.begin():
        from devpilot.runs.models import ToolObservation

        session.add(
            ToolObservation(
                run_id=UUID(rid),
                call_id="source-fixture",
                name="read_document_excerpt",
                arguments={"evidence_id": "E1"},
                result={"ok": True, "data": {"excerpt": "deleted-source-fixture"}},
                execution_generation=1,
            )
        )
    did = uploaded["document"]["id"]
    revision = (await owner.get(f"/api/v1/spaces/{sid}/documents/{did}")).json()["revision"]
    assert (
        await owner.delete(
            f"/api/v1/spaces/{sid}/documents/{did}", params={"expected_revision": revision}
        )
    ).status_code == 204
    hidden = (await owner.get(f"/api/v1/runs/{rid}/telemetry")).json()
    assert hidden["hidden_index_versions"] == 1 and hidden["indexing"]["call_count"] == 0
    assert hidden["source_unavailable"] and all(
        tool["arguments"] is None and tool["result"] is None for tool in hidden["tools"]
    )
