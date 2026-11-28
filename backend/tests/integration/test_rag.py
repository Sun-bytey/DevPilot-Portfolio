import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from backend.tests.identity_support import Harness
from backend.tests.integration.test_knowledge import upload
from sqlalchemy import func, select

from devpilot.jobs.models import Job
from devpilot.knowledge.indexing import execute_index
from devpilot.llm.client import ChatClient
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.llm.models import ModelCall
from devpilot.llm.schemas import ChatResult, EmbeddingResult
from devpilot.retrieval.bm25 import cache
from devpilot.retrieval.tokenization import tokenize
from devpilot.runs.models import Message, Run
from devpilot.runs.runner import execute_rag, fail_stale_runs

pytestmark = pytest.mark.integration


class FixtureEmbedding(EmbeddingClient):
    def __init__(self, settings):
        self.settings, self.calls = settings, 0

    async def embed_texts(self, texts, *, purpose="document"):
        self.calls += 1
        vectors = []
        for body in texts:
            vector = [0.0] * 512
            for word in tokenize(body):
                vector[int(hashlib.sha256(word.encode()).hexdigest()[:8], 16) % 512] += 1
            vector[511] += 0.001
            vectors.append(vector)
        return EmbeddingResult(
            vectors=vectors,
            model=self.settings.embedding_model,
            dimension=512,
            profile=self.settings.embedding_profile,
            duration_ms=1,
        )


class FixtureChat(ChatClient):
    def __init__(self, settings, mode="valid"):
        self.settings, self.mode, self.calls = settings, mode, 0
        self.entered, self.release = asyncio.Event(), asyncio.Event()

    async def complete(self, messages, **kwargs):
        self.calls += 1
        self.entered.set()
        if self.mode == "pause":
            await self.release.wait()
        if self.mode == "timeout":
            raise TimeoutError("fixture model timeout")
        data = next(
            json.loads(message.content)
            for message in reversed(messages)
            if message.role == "user" and message.content and message.content.startswith("{")
        )
        if kwargs["response_model"].__name__ == "Grades":
            grades = [{"chunk_id": item["chunk_id"], "grade": 3} for item in data["sources"]]
            if self.mode == "invalid":
                grades[0]["chunk_id"] = "invented-chunk"
            value = {"grades": grades}
        else:
            label = "E404" if self.mode == "invalid" else data["sources"][0]["evidence_id"]
            value = {
                "status": "answered",
                "summary": "以下结论来自已提供的资料。",
                "observed_facts": [
                    {"text": data["sources"][0]["excerpt"][:80], "evidence_ids": [label]}
                ],
                "hypotheses": [],
                "recommended_checks": [],
                "conflicts": [],
                "missing_information": [],
                "citations": [label],
                "issue_draft": None,
            }
        return ChatResult(content=json.dumps(value), structured=value, finish_reason="stop")


@pytest.fixture
def rag(harness: Harness):
    settings = harness.settings.model_copy(
        update={
            "embedding_profile": "s06-deterministic-fixture-512",
            "retrieval_cache_prefix": harness.settings.auth_rate_prefix + ":retrieval:",
            "embedding_provider": "fastembed",
            "embedding_model": "BAAI/bge-small-zh-v1.5",
            "embedding_dim": 512,
            "index_batch_size": 2,
        }
    )
    harness.settings = harness.app.state.settings = settings
    harness.app.state.embedding_client = FixtureEmbedding(settings)
    harness.app.state.chat_client = FixtureChat(settings)
    yield harness
    cache.entries.clear()


async def setup(rag):
    owner = await rag.login("owner")
    sid = (await rag.space(owner))["id"]
    uploaded = (
        await upload(
            owner,
            sid,
            data="# 领取接口\n\nPOST /api/claims 使用 Idempotency-Key，保存24小时。\n".encode(),
            versions='["v2.1"]',
        )
    ).json()
    await execute_index(UUID(uploaded["job_id"]), 1, rag.settings, rag.app.state.embedding_client)
    response = await owner.post(
        f"/api/v1/spaces/{sid}/conversations",
        json={"title": "领取问题"},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 201, response.text
    return owner, sid, uploaded, response.json()["id"]


async def create_run(owner, cid, *, key=None, **extra):
    return await owner.post(
        f"/api/v1/conversations/{cid}/runs",
        json={"input": "领取接口的 Idempotency-Key 保存多久？", "product_version": "v2.1", **extra},
        headers={"Idempotency-Key": key or str(uuid4())},
    )


async def run_job(rag, run_id, *, model=None, generation=1):
    async with rag.app.state.session_factory() as session:
        job = await session.scalar(select(Job).where(Job.resource_id == UUID(run_id)))
    await execute_rag(
        job.id,
        generation,
        rag.settings,
        rag.app.state.embedding_client,
        model or rag.app.state.chat_client,
    )
    return job.id


async def test_persistent_queue_idempotency_private_history_and_terminal(rag):
    owner, sid, uploaded, cid = await setup(rag)
    key = str(uuid4())
    first = await create_run(owner, cid, key=key)
    assert first.status_code == 202, first.text
    rid = first.json()["id"]
    assert first.json()["status"] == "queued" and first.json()["last_seq"] == 1
    assert (await create_run(owner, cid, key=key)).json()["id"] == rid
    assert (await create_run(owner, cid)).status_code == 409
    assert (await create_run(owner, cid, key=key, input="不同问题")).status_code == 409
    await rag.add(owner, sid, "maintainer", "maintainer")
    manager = await rag.login("maintainer")
    for path in [f"/conversations/{cid}", f"/runs/{rid}"]:
        assert (await manager.get("/api/v1" + path)).status_code == 404
    assert (await manager.get(f"/api/v1/spaces/{sid}/runs")).json()["items"] == []
    jid = await run_job(rag, rid)
    await run_job(rag, rid)
    result = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert result["status"] == "succeeded" and result["last_seq"] == 4
    assert result["result"]["citations"] == ["E1"] and result["attempts"] == 1
    assert [event["type"] for event in result["events"]] == [
        "queued",
        "running",
        "retrieved",
        "succeeded",
    ]
    evidence = (
        await owner.get(f"/api/v1/runs/{rid}/evidence/{result['evidence'][0]['id']}")
    ).json()
    assert not evidence["source_unavailable"] and "24小时" in evidence["source"]["excerpt"]
    assert (
        await manager.get(f"/api/v1/runs/{rid}/evidence/{result['evidence'][0]['id']}")
    ).status_code == 404
    assert (await owner.get(f"/api/v1/runs/{rid}/evidence/{uuid4()}")).status_code == 404
    history = (await owner.get(f"/api/v1/conversations/{cid}")).json()["messages"]
    assert len(history) == 2 and {item["role"] for item in history} == {"user", "assistant"}
    async with rag.app.state.session_factory() as session:
        assert (await session.get(Job, jid)).status == "succeeded"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Message)
                .where(Message.run_id == UUID(rid), Message.role == "assistant")
            )
            == 1
        )
        calls = list(await session.scalars(select(ModelCall).where(ModelCall.run_id == UUID(rid))))
        assert any(call.purpose == "rag_answer" for call in calls)
    assert (await create_run(owner, cid)).status_code == 202


async def test_same_conversation_concurrent_creation_is_serialized(rag):
    owner, _, _, cid = await setup(rag)
    results = await asyncio.gather(create_run(owner, cid), create_run(owner, cid))
    assert sorted(item.status_code for item in results) == [202, 409]


async def test_vector_hybrid_filters_cache_and_exact_product_version(rag):
    owner, sid, _, _ = await setup(rag)
    for mode in ["vector", "hybrid", "hybrid_rerank"]:
        body = {
            "query": "POST /api/claims Idempotency-Key",
            "product_version": "v2.1",
            "config": {"mode": mode},
        }
        first = await owner.post(f"/api/v1/spaces/{sid}/search", json=body)
        assert first.status_code == 200, first.text
        assert first.json()["hits"] and "24小时" in first.json()["hits"][0]["excerpt"]
        assert (await owner.post(f"/api/v1/spaces/{sid}/search", json=body)).json()["cache_hit"]
    empty = await owner.post(
        f"/api/v1/spaces/{sid}/search", json={"query": "领取", "product_version": "v20"}
    )
    assert empty.json()["hits"] == []
    outsider = await rag.login("outsider")
    assert (
        await outsider.post(f"/api/v1/spaces/{sid}/search", json={"query": "领取"})
    ).status_code == 404


async def test_product_version_selects_matching_historical_ready_version(rag):
    owner = await rag.login("owner")
    sid = (await rag.space(owner))["id"]
    first = (
        await upload(
            owner,
            sid,
            data="# 领取接口 v1\n\nPOST /v1/claims 需要 activity_id 和 user_id。\n".encode(),
            versions='["v1"]',
        )
    ).json()
    await execute_index(UUID(first["job_id"]), 1, rag.settings, rag.app.state.embedding_client)
    second = (
        await upload(
            owner,
            sid,
            document_id=first["document"]["id"],
            data="# 领取接口 v2\n\nPOST /v2/claims 使用 X-Request-Key 标识逻辑操作。\n".encode(),
            versions='["v2"]',
        )
    ).json()
    await execute_index(UUID(second["job_id"]), 1, rag.settings, rag.app.state.embedding_client)
    third = (
        await upload(
            owner,
            sid,
            document_id=first["document"]["id"],
            data="# 领取接口 v2.1\n\nPOST /v2.1/claims 使用 X-Request-Key，保存24小时。\n".encode(),
            versions='["v2.1"]',
        )
    ).json()
    await execute_index(UUID(third["job_id"]), 1, rag.settings, rag.app.state.embedding_client)

    expected = {
        "v1": (first["version"]["id"], "POST /v1/claims"),
        "v2": (second["version"]["id"], "POST /v2/claims"),
        "v2.1": (third["version"]["id"], "POST /v2.1/claims"),
    }
    for version, (version_id, fact) in expected.items():
        body = {"query": fact, "product_version": version}
        cold = (await owner.post(f"/api/v1/spaces/{sid}/search", json=body)).json()
        assert cold["hits"], version
        assert cold["hits"][0]["version_id"] == version_id
        assert fact in cold["hits"][0]["excerpt"]
        warm = (await owner.post(f"/api/v1/spaces/{sid}/search", json=body)).json()
        assert warm["cache_hit"]
        assert [hit["chunk_id"] for hit in warm["hits"]] == [
            hit["chunk_id"] for hit in cold["hits"]
        ]

    current_only = (
        await owner.post(f"/api/v1/spaces/{sid}/search", json={"query": "POST /v1/claims"})
    ).json()
    assert current_only["hits"]
    assert {hit["version_id"] for hit in current_only["hits"]} == {third["version"]["id"]}


@pytest.mark.parametrize("mode", ["invalid", "timeout"])
async def test_rerank_invalid_or_timeout_falls_back_to_existing_sources(rag, mode):
    owner, sid, _, _ = await setup(rag)
    rag.app.state.chat_client = FixtureChat(rag.settings, mode)
    response = await owner.post(
        f"/api/v1/spaces/{sid}/search", json={"query": "领取", "config": {"mode": "hybrid_rerank"}}
    )
    assert response.status_code == 200 and response.json()["warnings"]
    assert response.json()["hits"] and "24小时" in response.json()["hits"][0]["excerpt"]


async def test_invalid_answer_never_becomes_a_formal_message(rag):
    owner, _, _, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    await run_job(rag, rid, model=FixtureChat(rag.settings, "invalid"))
    result = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert result["status"] == "failed" and result["error"] == "INVALID_CITATION"
    assert result["result"] is None
    async with rag.app.state.session_factory() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(Message).where(Message.role == "assistant")
            )
            == 0
        )


async def test_new_run_uses_new_version_and_old_run_keeps_manifest(rag):
    owner, sid, source, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    await run_job(rag, rid)
    newer = (
        await upload(
            owner,
            sid,
            document_id=source["document"]["id"],
            data="# 领取接口\n\nPOST /api/claims 使用 Idempotency-Key，保存48小时。\n".encode(),
            versions='["v2.1"]',
        )
    ).json()
    await execute_index(UUID(newer["job_id"]), 1, rag.settings, rag.app.state.embedding_client)
    old = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert (
        old["corpus_changed"]
        and old["result"]
        and old["corpus_manifest"]["version_ids"] == [source["version"]["id"]]
    )
    fresh = (await create_run(owner, cid)).json()
    assert fresh["corpus_manifest"]["version_ids"] == [newer["version"]["id"]]
    await run_job(rag, fresh["id"])
    answer = (await owner.get(f"/api/v1/runs/{fresh['id']}")).json()
    evidence = (
        await owner.get(f"/api/v1/runs/{fresh['id']}/evidence/{answer['evidence'][0]['id']}")
    ).json()
    assert "48小时" in evidence["source"]["excerpt"]


async def test_deletion_hides_answer_messages_evidence_and_cached_hits(rag):
    owner, sid, source, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    await run_job(rag, rid)
    before = (await owner.get(f"/api/v1/runs/{rid}")).json()
    search = {"query": "领取", "product_version": "v2.1"}
    assert (await owner.post(f"/api/v1/spaces/{sid}/search", json=search)).json()["hits"]
    assert (
        await owner.delete(
            f"/api/v1/spaces/{sid}/documents/{source['document']['id']}?expected_revision=1"
        )
    ).status_code == 204
    after = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert after["source_unavailable"] and after["result"] is None
    evidence = (
        await owner.get(f"/api/v1/runs/{rid}/evidence/{before['evidence'][0]['id']}")
    ).json()
    assert evidence["source_unavailable"] and evidence["source"] is None
    history = (await owner.get(f"/api/v1/conversations/{cid}")).json()["messages"]
    assert "隐藏" in next(item["content"] for item in history if item["role"] == "assistant")
    assert (await owner.post(f"/api/v1/spaces/{sid}/search", json=search)).json()["hits"] == []


async def test_delete_while_generation_waits_prevents_final_publication(rag):
    owner, sid, source, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    model = FixtureChat(rag.settings, "pause")
    task = asyncio.create_task(run_job(rag, rid, model=model))
    await asyncio.wait_for(model.entered.wait(), 10)
    await owner.delete(
        f"/api/v1/spaces/{sid}/documents/{source['document']['id']}?expected_revision=1"
    )
    model.release.set()
    await task
    result = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert (
        result["status"] == "failed"
        and result["error"] == "SOURCE_UNAVAILABLE"
        and result["result"] is None
    )


async def test_no_sources_finishes_without_a_model_call(rag):
    owner, _, _, cid = await setup(rag)
    rid = (await create_run(owner, cid, product_version="missing-version")).json()["id"]
    await run_job(rag, rid)
    answer = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert answer["status"] == "succeeded" and answer["result"]["status"] == "insufficient_evidence"
    assert rag.app.state.chat_client.calls == 0 and answer["evidence"] == []


@pytest.mark.parametrize("status", ["dispatched", "running"])
async def test_lost_worker_requeues_original_run_without_implicit_model_call(rag, status):
    owner, _, _, cid = await setup(rag)
    rid = (await create_run(owner, cid)).json()["id"]
    async with rag.app.state.session_factory() as session, session.begin():
        job = await session.scalar(select(Job).where(Job.resource_id == UUID(rid)))
        job.status = status
        job.dispatched_at = datetime.now(UTC) - timedelta(seconds=90)
        job.heartbeat_at = datetime.now(UTC) - timedelta(seconds=90)
        if status == "running":
            run = await session.get(Run, UUID(rid))
            run.status = "running"
            session.add(
                ModelCall(
                    job_id=job.id,
                    run_id=run.id,
                    purpose="rag_answer",
                    model="fixture",
                    embedding_profile=rag.settings.embedding_profile,
                    request_hash="0" * 64,
                    status="running",
                    usage={},
                )
            )
    await fail_stale_runs(rag.settings)
    result = (await owner.get(f"/api/v1/runs/{rid}")).json()
    assert result["status"] == "queued" and result["recovery_count"] == 1
    assert rag.app.state.chat_client.calls == 0
    if status == "running":
        async with rag.app.state.session_factory() as session:
            call = await session.scalar(select(ModelCall).where(ModelCall.run_id == UUID(rid)))
            assert call.status == "failed" and call.error_code == "WORKER_INTERRUPTED"
            assert call.cost_estimate is None
    assert (await create_run(owner, cid)).status_code == 409
    await run_job(rag, rid, generation=1)
    assert rag.app.state.chat_client.calls == 0
    await run_job(rag, rid, generation=2)
    assert (await owner.get(f"/api/v1/runs/{rid}")).json()["status"] == "succeeded"
    assert (await create_run(owner, cid)).status_code == 202


async def test_running_tasks_block_space_archive(rag):
    owner, sid, _, cid = await setup(rag)
    await create_run(owner, cid)
    response = await owner.post(
        f"/api/v1/spaces/{sid}/archive",
        json={"expected_revision": 1},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert (
        response.status_code == 409 and response.json()["error"]["code"] == "SPACE_HAS_ACTIVE_RUNS"
    )
