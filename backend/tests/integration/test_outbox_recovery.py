import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from backend.tests.identity_support import Harness
from backend.tests.integration.test_knowledge import MD, PDF, upload
from sqlalchemy import func, select, text

from devpilot.jobs.dispatcher import dispatch_once
from devpilot.jobs.models import Job, JobOutbox
from devpilot.jobs.recovery import recover_once
from devpilot.jobs.service import lock_key
from devpilot.knowledge.indexing import execute_index
from devpilot.knowledge.models import Chunk, Document, DocumentVersion
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.llm.models import ModelCall
from devpilot.llm.schemas import EmbeddingResult
from devpilot.spaces.models import Space

pytestmark = pytest.mark.integration


@pytest.fixture
def indexing(harness: Harness) -> Harness:
    settings = harness.settings.model_copy(
        update={
            "embedding_provider": "fastembed",
            "embedding_model": "BAAI/bge-small-zh-v1.5",
            "embedding_profile": "s05-deterministic-fixture-512",
            "embedding_dim": 512,
            "index_batch_size": 2,
        }
    )
    harness.settings = harness.app.state.settings = settings
    return harness


class TestEmbedding(EmbeddingClient):
    __test__ = False

    def __init__(self, settings, mode="valid"):
        super().__init__(settings)
        self.mode = mode
        self.calls = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def embed_texts(self, texts, *, purpose="document"):
        self.calls += 1
        self.entered.set()
        if self.mode == "pause":
            await self.release.wait()
        if self.mode == "timeout":
            raise TimeoutError("injected local model timeout")
        vectors = [[0.01] * (511 if self.mode == "dimension" else 512) for _ in texts]
        if self.mode == "count":
            vectors = vectors[:-1]
        if self.mode == "nan":
            vectors[0][0] = float("nan")
        return EmbeddingResult(
            vectors=vectors,
            model=self.settings.embedding_model,
            dimension=512,
            profile=self.settings.embedding_profile,
            duration_ms=1,
        )


async def create(indexing):
    client = await indexing.login("owner")
    sid = (await indexing.space(client))["id"]
    response = await upload(client, sid)
    assert response.status_code == 202
    return client, sid, response.json()


async def run(indexing, result, embedding=None, generation=1):
    await execute_index(
        UUID(result["job_id"]),
        generation,
        indexing.settings,
        embedding or TestEmbedding(indexing.settings),
    )


async def test_index_complete_and_duplicate_message_are_idempotent(indexing: Harness) -> None:
    owner, sid, result = await create(indexing)
    model = TestEmbedding(indexing.settings)
    await run(indexing, result, model)
    await run(indexing, result, model)
    vid, did = UUID(result["version"]["id"]), UUID(result["document"]["id"])
    async with indexing.app.state.session_factory() as session:
        document = await session.get(Document, did)
        version = await session.get(DocumentVersion, vid)
        job = await session.get(Job, UUID(result["job_id"]))
        chunks = list(await session.scalars(select(Chunk).where(Chunk.version_id == vid)))
        calls = list(await session.scalars(select(ModelCall)))
        assert version.index_status == "ready" and document.current_version_id == vid
        assert job.status == "succeeded" and job.attempts == job.execution_generation == 1
        assert len(chunks) == job.completed_chunks == job.total_chunks > 0
        assert all(
            len(item.embedding) == 512 and item.source_spans and item.tokens <= 510
            for item in chunks
        )
        assert all(
            call.status == "succeeded"
            and call.cost_estimate == 0
            and call.usage["total_tokens"] is None
            for call in calls
        )
        assert model.calls == len(calls)
        assert (await session.get(Space, UUID(sid))).corpus_revision == 1
    assert (await owner.get(f"/api/v1/spaces/{sid}/jobs/{job.id}")).json()["status"] == "succeeded"
    await indexing.add(owner, sid, "viewer", "viewer")
    viewer = await indexing.login("viewer")
    assert (await viewer.get(f"/api/v1/spaces/{sid}/jobs/{job.id}")).status_code == 403
    assert (await viewer.get(f"/api/v1/spaces/{sid}/versions/{vid}")).json()[
        "indexed_chunks"
    ] == len(chunks)


@pytest.mark.parametrize("failure", ["count", "dimension", "nan", "timeout"])
async def test_bad_embedding_never_replaces_current_and_retry_is_idempotent(
    indexing: Harness, failure: str
) -> None:
    owner, sid, first = await create(indexing)
    await run(indexing, first)
    newer = (await upload(owner, sid, document_id=first["document"]["id"], data=MD + b"new")).json()
    await run(indexing, newer, TestEmbedding(indexing.settings, failure))
    vid = newer["version"]["id"]
    async with indexing.app.state.session_factory() as session:
        assert (
            await session.get(Document, UUID(first["document"]["id"]))
        ).current_version_id == UUID(first["version"]["id"])
        assert (await session.get(DocumentVersion, UUID(vid))).index_status == "failed"
        failed_call = await session.scalar(
            select(ModelCall).where(ModelCall.job_id == UUID(newer["job_id"]))
        )
        assert failed_call.status == "failed" and failed_call.cost_estimate is None
    path = f"/api/v1/spaces/{sid}/versions/{vid}/retry-index"
    key = {"Idempotency-Key": str(uuid4())}
    retry = await owner.post(path, headers=key)
    assert retry.status_code == 202 and retry.json()["dispatch_generation"] == 2
    assert (await owner.post(path, headers=key)).json() == retry.json()
    await run(indexing, newer, generation=1)
    await run(indexing, newer, generation=2)
    async with indexing.app.state.session_factory() as session:
        assert (
            await session.get(Document, UUID(first["document"]["id"]))
        ).current_version_id == UUID(vid)
        assert (await session.get(Job, UUID(newer["job_id"]))).attempts == 2
    assert (await owner.post(path, headers={"Idempotency-Key": str(uuid4())})).status_code == 409


async def test_older_task_completes_late_without_overwriting_requested_version(
    indexing: Harness,
) -> None:
    owner, sid, old = await create(indexing)
    model = TestEmbedding(indexing.settings, "pause")
    task = asyncio.create_task(run(indexing, old, model))
    await asyncio.wait_for(model.entered.wait(), 10)
    newer = (
        await upload(owner, sid, document_id=old["document"]["id"], data=MD + b"latest")
    ).json()
    await run(indexing, newer)
    model.release.set()
    await task
    async with indexing.app.state.session_factory() as session:
        assert (
            await session.get(Document, UUID(old["document"]["id"]))
        ).current_version_id == UUID(newer["version"]["id"])
        assert (
            await session.get(DocumentVersion, UUID(old["version"]["id"]))
        ).index_status == "ready"
        assert (await session.get(Space, UUID(sid))).corpus_revision == 1


async def test_delete_during_inference_and_duplicate_worker_are_fenced(indexing: Harness) -> None:
    owner, sid, result = await create(indexing)
    model = TestEmbedding(indexing.settings, "pause")
    task = asyncio.create_task(run(indexing, result, model))
    await asyncio.wait_for(model.entered.wait(), 10)
    await run(indexing, result, model)
    assert model.calls == 1
    did = result["document"]["id"]
    assert (
        await owner.delete(f"/api/v1/spaces/{sid}/documents/{did}?expected_revision=1")
    ).status_code == 204
    model.release.set()
    await task
    async with indexing.app.state.session_factory() as session:
        assert (await session.get(Job, UUID(result["job_id"]))).status == "cancelled"
        assert (
            await session.get(DocumentVersion, UUID(result["version"]["id"]))
        ).index_status == "discarded"
        assert await session.scalar(select(func.count()).select_from(Chunk)) == 0


async def test_outbox_send_failure_retries_without_losing_committed_upload(
    indexing: Harness,
) -> None:
    _, _, result = await create(indexing)

    async def fail(job_id, generation):
        raise ConnectionError("injected broker failure")

    now = datetime.now(UTC) + timedelta(seconds=1)
    assert await dispatch_once(indexing.settings, fail, now=now) == 0
    async with indexing.app.state.session_factory() as session:
        job = await session.get(Job, UUID(result["job_id"]))
        outbox = await session.scalar(select(JobOutbox))
        assert job.status == "pending" and job.last_error == "BROKER_UNAVAILABLE"
        assert outbox.published_at is None and outbox.attempts == 1
    received = []

    async def success(job_id, generation):
        received.append((str(job_id), generation))

    assert await dispatch_once(indexing.settings, success, now=now + timedelta(seconds=5)) == 1
    assert received == [(result["job_id"], 1)]
    assert await dispatch_once(indexing.settings, success, now=now + timedelta(seconds=6)) == 0


async def test_recovery_requires_free_advisory_lock_and_increments_generation(
    indexing: Harness,
) -> None:
    _, _, result = await create(indexing)
    jid = UUID(result["job_id"])
    async with indexing.app.state.session_factory() as session, session.begin():
        job = await session.get(Job, jid)
        job.status = "running"
        job.heartbeat_at = datetime.now(UTC) - timedelta(minutes=5)
    async with indexing.app.state.engine.connect() as lease:
        await lease.execute(text("SELECT pg_advisory_lock(:key)"), {"key": lock_key(jid)})
        await lease.commit()
        assert await recover_once(indexing.settings) == 0
        await lease.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key(jid)})
        await lease.commit()
    assert await recover_once(indexing.settings) == 1
    async with indexing.app.state.session_factory() as session:
        job = await session.get(Job, jid)
        assert job.status == "pending" and job.dispatch_generation == 2
        assert await session.scalar(select(func.count()).select_from(JobOutbox)) == 2
    await run(indexing, result, generation=1)
    await run(indexing, result, generation=2)
    async with indexing.app.state.session_factory() as session:
        assert (await session.get(Job, jid)).status == "succeeded"


async def test_pdf_physical_pages_and_active_space_chunk_limit(indexing: Harness) -> None:
    owner, sid, first = await create(indexing)
    await run(indexing, first)
    pdf = (
        await upload(
            owner, sid, data=PDF.read_bytes(), filename="runbook.pdf", mime="application/pdf"
        )
    ).json()
    limited = indexing.settings.model_copy(update={"max_space_chunks": 2})
    await execute_index(UUID(pdf["job_id"]), 1, limited, TestEmbedding(limited))
    async with indexing.app.state.session_factory() as session:
        assert (await session.get(Job, UUID(pdf["job_id"]))).last_error == "CHUNK_LIMIT_EXCEEDED"
        assert (await session.get(Document, UUID(pdf["document"]["id"]))).current_version_id is None
        pages = list(
            await session.scalars(
                select(Chunk.locator).where(Chunk.version_id == UUID(pdf["version"]["id"]))
            )
        )
        assert {value["page_start"] for value in pages} == {1, 2}


async def test_publication_succeeds_but_database_ack_rolls_back_then_repeats(
    indexing: Harness,
) -> None:
    _, _, result = await create(indexing)
    async with indexing.app.state.engine.begin() as connection:
        await connection.execute(
            text(
                "CREATE FUNCTION fail_outbox_ack() RETURNS trigger LANGUAGE plpgsql AS $$ "
                "BEGIN IF NEW.published_at IS NOT NULL THEN "
                "RAISE EXCEPTION 'injected acknowledgement failure'; "
                "END IF; RETURN NEW; END $$"
            )
        )
        await connection.execute(
            text(
                "CREATE TRIGGER outbox_ack_failure BEFORE UPDATE ON job_outbox "
                "FOR EACH ROW EXECUTE FUNCTION fail_outbox_ack()"
            )
        )
    delivered = []

    async def publish(job_id, generation):
        delivered.append((str(job_id), generation))

    now = datetime.now(UTC) + timedelta(seconds=1)
    with pytest.raises(Exception, match="acknowledgement failure"):
        await dispatch_once(indexing.settings, publish, now=now)
    async with indexing.app.state.engine.begin() as connection:
        await connection.execute(text("DROP TRIGGER outbox_ack_failure ON job_outbox"))
    assert await dispatch_once(indexing.settings, publish, now=now + timedelta(seconds=31)) == 1
    assert delivered == [(result["job_id"], 1)] * 2
    model = TestEmbedding(indexing.settings)
    await run(indexing, result, model)
    calls = model.calls
    await run(indexing, result, model)
    assert model.calls == calls


async def test_partial_batch_failure_retry_rebuilds_without_duplicate_chunks(
    indexing: Harness,
) -> None:
    owner, sid, base = await create(indexing)
    result = (
        await upload(
            owner,
            sid,
            document_id=base["document"]["id"],
            data=b"# A\n\none\n\n# B\n\ntwo\n\n# C\n\nthree\n",
        )
    ).json()
    settings = indexing.settings.model_copy(update={"index_batch_size": 1})

    class FailSecond(TestEmbedding):
        async def embed_texts(self, texts, *, purpose="document"):
            if self.calls == 1:
                raise TimeoutError("injected second-batch timeout")
            return await super().embed_texts(texts, purpose=purpose)

    await execute_index(UUID(result["job_id"]), 1, settings, FailSecond(settings))
    async with indexing.app.state.session_factory() as session:
        job = await session.get(Job, UUID(result["job_id"]))
        assert job.status == "failed" and job.completed_chunks == 1 and job.total_chunks == 3
    response = await owner.post(
        f"/api/v1/spaces/{sid}/versions/{result['version']['id']}/retry-index",
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 202
    await execute_index(UUID(result["job_id"]), 2, settings, TestEmbedding(settings))
    async with indexing.app.state.session_factory() as session:
        rows = list(
            await session.scalars(
                select(Chunk).where(Chunk.version_id == UUID(result["version"]["id"]))
            )
        )
        assert sorted(row.ordinal for row in rows) == [0, 1, 2]
        assert len({row.id for row in rows}) == 3
        assert (await session.get(Job, UUID(result["job_id"]))).status == "succeeded"


async def test_real_batch_timeout_and_source_integrity_fail_closed(indexing: Harness) -> None:
    from devpilot.knowledge.storage import FileStorage

    owner, sid, result = await create(indexing)
    settings = indexing.settings.model_copy(update={"index_batch_timeout_seconds": 0.05})
    await execute_index(UUID(result["job_id"]), 1, settings, TestEmbedding(settings, "pause"))
    async with indexing.app.state.session_factory() as session:
        assert (await session.get(Job, UUID(result["job_id"]))).last_error == "MODEL_TIMEOUT"
    other = (await upload(owner, sid, title="待校验的资料")).json()
    storage = FileStorage(indexing.settings)
    source = next(storage.root.rglob(f"{other['version']['id']}/source.md"))
    source.write_bytes(b"tampered")
    model = TestEmbedding(indexing.settings)
    await run(indexing, other, model)
    assert model.calls == 0
    async with indexing.app.state.session_factory() as session:
        assert (
            await session.get(Job, UUID(other["job_id"]))
        ).last_error == "SOURCE_CHECKSUM_MISMATCH"


async def test_lost_lock_connection_stops_executor_before_activation(indexing: Harness) -> None:
    _, _, result = await create(indexing)
    settings = indexing.settings.model_copy(update={"job_heartbeat_seconds": 0.05})
    jid = UUID(result["job_id"])
    model = TestEmbedding(settings, "pause")
    task = asyncio.create_task(execute_index(jid, 1, settings, model))
    await asyncio.wait_for(model.entered.wait(), 10)
    key = lock_key(jid)
    async with indexing.app.state.engine.begin() as connection:
        pid = await connection.scalar(
            text(
                "SELECT pid FROM pg_locks WHERE locktype='advisory' "
                "AND classid=:high AND objid=:low AND granted"
            ),
            {"high": (key >> 32) & 0xFFFFFFFF, "low": key & 0xFFFFFFFF},
        )
        assert pid is not None
        assert await connection.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
    await asyncio.wait_for(task, 5)
    async with indexing.app.state.session_factory() as session, session.begin():
        job = await session.get(Job, jid)
        assert job.status == "running"
        job.heartbeat_at = datetime.now(UTC) - timedelta(minutes=5)
        assert (
            await session.get(Document, UUID(result["document"]["id"]))
        ).current_version_id is None
    assert await recover_once(indexing.settings) == 1
    await run(indexing, result, generation=2)
    async with indexing.app.state.session_factory() as session:
        assert (await session.get(Job, jid)).status == "succeeded"


async def test_dispatched_loss_recovery_limit_and_job_scope(indexing: Harness) -> None:
    owner, sid, result = await create(indexing)
    jid = UUID(result["job_id"])
    async with indexing.app.state.session_factory() as session, session.begin():
        job = await session.get(Job, jid)
        job.status = "dispatched"
        job.dispatched_at = datetime.now(UTC) - timedelta(minutes=5)
        job.recoveries = indexing.settings.job_max_recoveries
    assert await recover_once(indexing.settings) == 0
    async with indexing.app.state.session_factory() as session:
        assert (await session.get(Job, jid)).last_error == "RECOVERY_LIMIT"
    other_sid = (await indexing.space(owner, "其他空间"))["id"]
    assert (await owner.get(f"/api/v1/spaces/{other_sid}/jobs/{jid}")).status_code == 404
    await indexing.add(owner, sid, "viewer", "viewer")
    viewer = await indexing.login("viewer")
    assert (
        await viewer.post(
            f"/api/v1/spaces/{sid}/versions/{result['version']['id']}/retry-index",
            headers={"Idempotency-Key": str(uuid4())},
        )
    ).status_code == 403


async def test_s04_pending_versions_backfilled_and_vector_dimension_drift_detected(
    database_settings,
) -> None:
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from alembic.util.exc import CommandError

    from devpilot.auth.models import User
    from devpilot.db import create_engine, create_session_factory
    from devpilot.spaces.models import SpaceMember

    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    config.attributes["database_url"] = database_settings.database_url.get_secret_value()
    await asyncio.to_thread(command.upgrade, config, "0004_document_versions")
    engine = create_engine(database_settings)
    uid, sid, did, vid = uuid4(), uuid4(), uuid4(), uuid4()
    try:
        async with create_session_factory(engine)() as session, session.begin():
            session.add(User(id=uid, username="preserved-s04", password_hash="test-only-hash"))
            await session.flush()
            session.add(Space(id=sid, owner_id=uid, name="迁移保留空间"))
            await session.flush()
            session.add(SpaceMember(space_id=sid, user_id=uid, role="owner"))
            session.add(
                Document(
                    id=did,
                    space_id=sid,
                    title="原有资料",
                    requested_version_id=vid,
                    next_version_no=2,
                )
            )
            await session.flush()
            session.add(
                DocumentVersion(
                    id=vid,
                    document_id=did,
                    version_no=1,
                    filename="source.md",
                    size_bytes=len(MD),
                    sha256="0" * 64,
                    object_key=f"{sid}/{did}/{vid}/source.md",
                    mime="text/markdown",
                    applicable_versions=["*"],
                    parser_version="legacy-parser",
                    chunker_version="legacy-chunker",
                    embedding_profile="legacy-profile",
                )
            )
        await asyncio.to_thread(command.upgrade, config, "head")
        await asyncio.to_thread(command.check, config)
        async with engine.begin() as connection:
            assert await connection.scalar(text("SELECT resource_id FROM jobs")) == vid
            assert await connection.scalar(text("SELECT count(*) FROM job_outbox")) == 1
            await connection.execute(
                text("ALTER TABLE chunks ALTER COLUMN embedding TYPE public.vector(256)")
            )
        with pytest.raises(CommandError):
            await asyncio.to_thread(command.check, config)
        await asyncio.to_thread(command.downgrade, config, "0004_document_versions")
        async with engine.connect() as connection:
            assert (
                await connection.scalar(
                    text("SELECT title FROM documents WHERE id=:id"), {"id": did}
                )
                == "原有资料"
            )
    finally:
        await engine.dispose()


async def test_standalone_index_process_registers_all_foreign_key_models(indexing: Harness) -> None:
    import os
    import subprocess
    import sys

    _, _, result = await create(indexing)
    environment = os.environ.copy()
    environment.update(
        DATABASE_URL=indexing.settings.database_url.get_secret_value(),
        UPLOAD_ROOT=str(indexing.settings.upload_root),
        EMBEDDING_DIM="512",
        EMBEDDING_PROFILE=indexing.settings.embedding_profile,
    )
    script = """
import asyncio,sys,faulthandler
faulthandler.dump_traceback_later(60, repeat=True)
from uuid import UUID
from devpilot.config import get_settings
from devpilot.db import Base,create_engine,create_session_factory
from devpilot.jobs.models import Job
from devpilot.knowledge.indexing import execute_index
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.llm.schemas import EmbeddingResult
class LocalFixture(EmbeddingClient):
    async def embed_texts(self,texts,*,purpose='document'):
        return EmbeddingResult(
            vectors=[[0.01]*512 for _ in texts],model=self.settings.embedding_model,
            dimension=512,profile=self.settings.embedding_profile,duration_ms=1
        )
async def main():
    settings=get_settings()
    jid=UUID(sys.argv[1])
    await execute_index(jid,1,settings,LocalFixture(settings))
    assert 'users' in Base.metadata.tables
    engine=create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            assert (await session.get(Job,jid)).status=='succeeded'
    finally: await engine.dispose()
asyncio.run(main(),loop_factory=(
    asyncio.SelectorEventLoop if sys.platform=='win32' else asyncio.new_event_loop
))
"""
    # Coverage tracing of jieba HMM data imports takes about 60s on Python 3.12.
    # This is a cold-process registration check, not an application latency limit.
    try:
        process = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", script, result["job_id"]],
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired as error:
        pytest.fail(f"Standalone worker exceeded 120s. Stack: {error.stderr!r}")
    assert process.returncode == 0, process.stderr


async def test_document_seed_is_repeatable_after_idempotency_expiry_and_keeps_newer_upload(
    indexing: Harness,
) -> None:
    import json
    import os
    import subprocess
    import sys

    from sqlalchemy import delete

    from devpilot.idempotency import IdempotencyRecord

    owner, sid, _ = await create(indexing)
    environment = os.environ.copy()
    environment.update(
        DATABASE_URL=indexing.settings.database_url.get_secret_value(),
        UPLOAD_ROOT=str(indexing.settings.upload_root),
        EMBEDDING_DIM="512",
        EMBEDDING_PROFILE=indexing.settings.embedding_profile,
    )

    async def seed():
        process = await asyncio.to_thread(
            subprocess.run,
            [
                sys.executable,
                "scripts/seed.py",
                "--space-id",
                sid,
                "--actor-username",
                "owner",
                "--include-documents",
            ],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert process.returncode == 0, process.stderr
        return json.loads(process.stdout)

    first = await seed()
    from devpilot.config import PROJECT_ROOT

    manifest = json.loads(
        (PROJECT_ROOT / "samples/documents/manifest.json").read_text(encoding="utf-8")
    )
    assert len(first["documents"]) == len(manifest["sources"]) == 14
    assert first == await seed()
    did = first["documents"][0]["document_id"]
    assert {item["document_id"] for item in first["documents"][:3]} == {did}
    async with indexing.app.state.session_factory() as session:
        version = await session.get(DocumentVersion, UUID(first["documents"][2]["version_id"]))
        assert version.version_no == 3 and version.applicable_versions == ["v2.1"]
    manual = (
        await upload(owner, sid, document_id=did, data=MD + b"human v3", versions='["v3"]')
    ).json()
    async with indexing.app.state.session_factory() as session, session.begin():
        await session.execute(
            delete(IdempotencyRecord).where(IdempotencyRecord.scope.like("%document%"))
        )
    assert first == await seed()
    async with indexing.app.state.session_factory() as session:
        assert (await session.get(Document, UUID(did))).requested_version_id == UUID(
            manual["version"]["id"]
        )
