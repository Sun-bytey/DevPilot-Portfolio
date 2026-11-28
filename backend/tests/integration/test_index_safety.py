import asyncio
from uuid import UUID, uuid4

import pytest
from backend.tests.identity_support import Harness
from backend.tests.integration.test_knowledge import MD, upload
from backend.tests.integration.test_outbox_recovery import TestEmbedding, create, run
from backend.tests.integration.test_outbox_recovery import indexing as indexing
from sqlalchemy import delete, func, select, text

from devpilot.jobs.models import Job, JobOutbox
from devpilot.knowledge import indexing as pipeline
from devpilot.knowledge.models import Chunk, Document, DocumentVersion
from devpilot.spaces.models import Space

pytestmark = pytest.mark.integration


async def test_heartbeat_stops_a_cancelled_job_while_model_waits(indexing: Harness) -> None:
    owner, sid, result = await create(indexing)
    settings = indexing.settings.model_copy(update={"job_heartbeat_seconds": 0.05})
    model = TestEmbedding(settings, "pause")
    task = asyncio.create_task(pipeline.execute_index(UUID(result["job_id"]), 1, settings, model))
    await asyncio.wait_for(model.entered.wait(), 10)
    await owner.delete(
        f"/api/v1/spaces/{sid}/documents/{result['document']['id']}?expected_revision=1"
    )
    await asyncio.wait_for(task, 5)
    async with indexing.app.state.session_factory() as session:
        assert (await session.get(Job, UUID(result["job_id"]))).status == "cancelled"
        assert await session.scalar(select(func.count()).select_from(Chunk)) == 0


async def test_deleted_document_wins_over_a_late_model_failure(indexing: Harness) -> None:
    owner, sid, result = await create(indexing)

    class LateFailure(TestEmbedding):
        async def embed_texts(self, texts, *, purpose="document"):
            await super().embed_texts(texts, purpose=purpose)
            raise TimeoutError("late fixture failure")

    model = LateFailure(indexing.settings, "pause")
    task = asyncio.create_task(run(indexing, result, model))
    await asyncio.wait_for(model.entered.wait(), 10)
    await owner.delete(
        f"/api/v1/spaces/{sid}/documents/{result['document']['id']}?expected_revision=1"
    )
    model.release.set()
    await task
    async with indexing.app.state.session_factory() as session:
        job = await session.get(Job, UUID(result["job_id"]))
        assert job.status == "cancelled" and job.last_error == "SOURCE_DELETED"
        assert (
            await session.get(DocumentVersion, UUID(result["version"]["id"]))
        ).index_status == "discarded"


async def test_delete_after_last_chunk_commit_prevents_activation(
    indexing: Harness, monkeypatch
) -> None:
    owner, sid, result = await create(indexing)
    original = pipeline._batch

    async def delete_after_batch(*args, **kwargs):
        completed = await original(*args, **kwargs)
        response = await owner.delete(
            f"/api/v1/spaces/{sid}/documents/{result['document']['id']}?expected_revision=1"
        )
        assert response.status_code == 204
        return completed

    monkeypatch.setattr(pipeline, "_batch", delete_after_batch)
    await run(indexing, result)
    async with indexing.app.state.session_factory() as session:
        assert (
            await session.get(Document, UUID(result["document"]["id"]))
        ).current_version_id is None
        assert (await session.get(Job, UUID(result["job_id"]))).status == "cancelled"


@pytest.mark.parametrize("kind", ["missing", "config", "empty", "limit"])
async def test_unusable_sources_cannot_call_embedding_or_activate(
    indexing: Harness, kind: str
) -> None:
    from devpilot.knowledge.storage import FileStorage

    owner, sid, result = await create(indexing)
    settings = indexing.settings
    code = "SOURCE_UNAVAILABLE"
    if kind == "missing":
        next(FileStorage(settings).root.rglob("source.md")).unlink()
    elif kind == "config":
        settings = settings.model_copy(update={"embedding_profile": "other-profile"})
        code = "INDEX_CONFIG_MISMATCH"
    elif kind == "limit":
        settings = settings.model_copy(update={"max_space_chunks": 1})
        code = "CHUNK_LIMIT_EXCEEDED"
    else:
        result = (await upload(owner, sid, data="\u200b".encode(), title="不可见文本")).json()
        code = "EMPTY_DOCUMENT"
    model = TestEmbedding(settings)
    await pipeline.execute_index(UUID(result["job_id"]), 1, settings, model)
    assert model.calls == 0
    async with indexing.app.state.session_factory() as session:
        assert (await session.get(Job, UUID(result["job_id"]))).last_error == code


async def test_invalid_chunk_sources_and_silent_database_loss_fail_activation(
    indexing: Harness, monkeypatch
) -> None:
    owner, sid, result = await create(indexing)
    original = pipeline.chunk_document

    def bad_sources(*args, **kwargs):
        chunks = original(*args, **kwargs)
        chunks[0].source_spans = []
        return chunks

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "chunk_document", bad_sources)
        await run(indexing, result)
    async with indexing.app.state.session_factory() as session:
        assert (await session.get(Job, UUID(result["job_id"]))).last_error == "CHUNK_SOURCE_INVALID"
    newer = (
        await upload(owner, sid, document_id=result["document"]["id"], data=MD + b"new source")
    ).json()
    async with indexing.app.state.engine.begin() as connection:
        await connection.execute(
            text(
                "CREATE FUNCTION drop_first_chunk() RETURNS trigger LANGUAGE plpgsql AS $$ "
                "BEGIN IF NEW.ordinal=0 THEN RETURN NULL; END IF; RETURN NEW; END $$"
            )
        )
        await connection.execute(
            text(
                "CREATE TRIGGER drop_chunk BEFORE INSERT ON chunks "
                "FOR EACH ROW EXECUTE FUNCTION drop_first_chunk()"
            )
        )
    await run(indexing, newer)
    async with indexing.app.state.session_factory() as session:
        assert (await session.get(Job, UUID(newer["job_id"]))).last_error == "INDEX_INCOMPLETE"
        assert (
            await session.get(Document, UUID(result["document"]["id"]))
        ).current_version_id is None


async def test_incompatible_active_profile_is_preserved(indexing: Harness) -> None:
    _, sid, result = await create(indexing)
    async with indexing.app.state.session_factory() as session, session.begin():
        (await session.get(Space, UUID(sid))).active_embedding_profile = "other-existing-profile"
    await run(indexing, result)
    async with indexing.app.state.session_factory() as session:
        assert (
            await session.get(Job, UUID(result["job_id"]))
        ).last_error == "EMBEDDING_PROFILE_MISMATCH"
        assert (
            await session.get(Space, UUID(sid))
        ).active_embedding_profile == "other-existing-profile"
        assert (
            await session.get(Document, UUID(result["document"]["id"]))
        ).current_version_id is None


async def test_unknown_delivery_and_unowned_or_disconnected_lease_are_rejected(
    indexing: Harness,
) -> None:
    await pipeline.execute_index(uuid4(), 1, indexing.settings, TestEmbedding(indexing.settings))
    async with indexing.app.state.engine.connect() as connection:
        with pytest.raises(RuntimeError, match="lease lost"):
            await pipeline.verify_lease(connection, asyncio.Lock())
        await connection.invalidate()
        with pytest.raises(RuntimeError, match="disconnected"):
            await pipeline.verify_lease(connection, asyncio.Lock())


async def test_failed_legacy_version_without_job_can_retry_and_unknown_jobs_stay_private(
    indexing: Harness,
) -> None:
    owner, sid, result = await create(indexing)
    jid = UUID(result["job_id"])
    async with indexing.app.state.session_factory() as session, session.begin():
        await session.execute(delete(JobOutbox).where(JobOutbox.job_id == jid))
        await session.execute(delete(Job).where(Job.id == jid))
        (await session.get(DocumentVersion, UUID(result["version"]["id"]))).index_status = "failed"
    assert (await owner.get(f"/api/v1/spaces/{sid}/jobs/{jid}")).status_code == 404
    response = await owner.post(
        f"/api/v1/spaces/{sid}/versions/{result['version']['id']}/retry-index",
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 202 and response.json()["id"] != str(jid)
    assert (
        await owner.post(
            f"/api/v1/spaces/{sid}/versions/{uuid4()}/retry-index",
            headers={"Idempotency-Key": str(uuid4())},
        )
    ).status_code == 404
