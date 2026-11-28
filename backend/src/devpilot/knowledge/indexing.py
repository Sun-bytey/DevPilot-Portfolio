import asyncio
import hashlib
import json
import logging
import math
import os
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from time import perf_counter
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from devpilot.audit.service import record
from devpilot.config import Settings, get_settings
from devpilot.db import create_engine, create_session_factory, load_models
from devpilot.errors import AppError
from devpilot.jobs.models import Job
from devpilot.jobs.service import lock_key
from devpilot.knowledge.chunking import CHUNKER_VERSION, chunk_document, token_count
from devpilot.knowledge.models import Chunk, Document, DocumentVersion
from devpilot.knowledge.parsing import PARSER_VERSION, parse_document
from devpilot.knowledge.schemas import ChunkDraft
from devpilot.knowledge.storage import FileStorage
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.llm.models import ModelCall
from devpilot.llm.usage import Usage
from devpilot.retrieval.tokenization import TOKENIZER_VERSION, tokenize
from devpilot.spaces.models import Space

Factory = async_sessionmaker[AsyncSession]
logger = logging.getLogger(__name__)


@dataclass
class IndexRows:
    session: AsyncSession
    job: Job
    document: Document
    version: DocumentVersion
    space: Space

    def active(self, dispatch: int, execution: int) -> bool:
        return (
            self.job.dispatch_generation == dispatch
            and self.job.execution_generation == execution
            and self.job.status == "running"
            and self.document.deleted_at is None
        )


@asynccontextmanager
async def locked_index(factory: Factory, job_id: UUID) -> AsyncIterator[IndexRows | None]:
    async with factory() as session, session.begin():
        initial = await session.get(Job, job_id)
        version = await session.get(DocumentVersion, initial.resource_id) if initial else None
        if initial is None or version is None or initial.kind != "document_index":
            yield None
            return
        space = await session.scalar(
            select(Space).where(Space.id == initial.space_id).with_for_update()
        )
        document = await session.scalar(
            select(Document)
            .where(Document.id == version.document_id, Document.space_id == initial.space_id)
            .with_for_update()
        )
        job = await session.scalar(
            select(Job)
            .where(Job.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        await session.refresh(version)
        if space is None or document is None or job is None:
            yield None
            return
        yield IndexRows(session, job, document, version, space)


def read_chunks(
    settings: Settings,
    version: dict[str, str],
    document_id: UUID,
    version_id: UUID,
    tags: list[str],
) -> tuple[list[ChunkDraft], list[str]]:
    path = FileStorage(settings).object_path(version["object_key"])
    try:
        with path.open("rb") as stream:
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        raise AppError("SOURCE_UNAVAILABLE", "资料原文不可读取。") from None
    if checksum != version["sha256"]:
        raise AppError("SOURCE_CHECKSUM_MISMATCH", "资料原文校验失败。")
    if (
        version["parser_version"] != PARSER_VERSION
        or version["chunker_version"] != CHUNKER_VERSION
        or version["embedding_profile"] != settings.embedding_profile
        or settings.embedding_dim != 512
    ):
        raise AppError("INDEX_CONFIG_MISMATCH", "索引配置与上传版本不一致。")
    parsed = parse_document(path, version["mime"], settings.max_pdf_pages)
    chunks = chunk_document(parsed, document_id, version_id, tags)
    if not chunks:
        raise AppError("EMPTY_DOCUMENT", "文档没有可索引文本。")
    if len(chunks) > settings.max_space_chunks:
        raise AppError("CHUNK_LIMIT_EXCEEDED", "文档片段数量超过空间上限。")
    return chunks, parsed.warnings


async def _heartbeat(
    factory: Factory,
    connection: AsyncConnection,
    guard: asyncio.Lock,
    job_id: UUID,
    dispatch: int,
    execution: int,
    interval: float,
    owner: asyncio.Task[object],
    lease_lost: asyncio.Event,
) -> None:
    try:
        while True:
            await asyncio.sleep(interval)
            await verify_lease(connection, guard)
            async with locked_index(factory, job_id) as rows:
                if rows is None or not rows.active(dispatch, execution):
                    lease_lost.set()
                    owner.cancel()
                    return
                rows.job.heartbeat_at = datetime.now(UTC)
    except asyncio.CancelledError:
        raise
    except Exception:
        lease_lost.set()
        owner.cancel()


async def verify_lease(connection: AsyncConnection, guard: asyncio.Lock) -> None:
    async with guard:
        if connection.invalidated:
            raise RuntimeError("Index execution lease disconnected")
        held = await connection.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory' "
                "AND pid=pg_backend_pid() AND granted)"
            )
        )
        await connection.commit()
        if not held:
            raise RuntimeError("Index execution lease lost")


async def _failure(
    factory: Factory, job_id: UUID, dispatch: int, execution: int, code: str
) -> None:
    async with locked_index(factory, job_id) as rows:
        if rows is None or not rows.active(dispatch, execution):
            return
        rows.job.status = "failed"
        rows.job.last_error = code[:100]
        rows.job.heartbeat_at = datetime.now(UTC)
        rows.version.index_status = "failed"
        rows.version.error_code = code[:100]


async def _batch(
    factory: Factory,
    client: EmbeddingClient,
    settings: Settings,
    job_id: UUID,
    dispatch: int,
    execution: int,
    batch: list[ChunkDraft],
    check_lease: AsyncConnection,
    guard: asyncio.Lock,
) -> bool:
    await verify_lease(check_lease, guard)
    call_id = uuid4()
    from devpilot.llm.metering import settle, snapshot
    from devpilot.llm.usage import Attempt

    pricing = snapshot(settings, local=True)
    async with locked_index(factory, job_id) as rows:
        if rows is None or not rows.active(dispatch, execution):
            return False
        rows.session.add(
            ModelCall(
                id=call_id,
                job_id=job_id,
                model=settings.embedding_model,
                embedding_profile=settings.embedding_profile,
                request_hash=hashlib.sha256(
                    json.dumps(
                        {
                            "profile": settings.embedding_profile,
                            "texts": [chunk.text for chunk in batch],
                        },
                        ensure_ascii=False,
                    ).encode()
                ).hexdigest(),
                status="running",
                usage=Usage().model_dump(mode="json"),
                metering=settle(pricing, [Attempt(number=1)]),
            )
        )
    started = perf_counter()
    try:
        async with asyncio.timeout(settings.index_batch_timeout_seconds):
            result = await client.embed_texts([chunk.text for chunk in batch])
        vectors = result.vectors
        if (
            result.profile != settings.embedding_profile
            or result.dimension != 512
            or len(vectors) != len(batch)
            or any(
                len(vector) != 512 or any(not math.isfinite(number) for number in vector)
                for vector in vectors
            )
        ):
            raise AppError("EMBEDDING_SHAPE_MISMATCH", "向量返回数量、维度或配置不匹配。")
    except BaseException as error:
        async with factory() as session, session.begin():
            call = await session.get(ModelCall, call_id)
            if call:
                call.status = "failed"
                call.error_code = (
                    error.code
                    if isinstance(error, AppError)
                    else "MODEL_TIMEOUT"
                    if isinstance(error, TimeoutError)
                    else "MODEL_INTERRUPTED"
                )
                call.duration_ms = (perf_counter() - started) * 1000
                call.metering = settle(
                    pricing,
                    [Attempt(number=1, outcome="transport_error", duration_ms=call.duration_ms)],
                )
        raise
    async with factory() as session, session.begin():
        call = await session.get(ModelCall, call_id)
        assert call is not None
        call.status = "succeeded"
        call.usage = result.usage.model_dump(mode="json")
        call.duration_ms = (perf_counter() - started) * 1000
        call.cost_estimate = result.cost
        call.metering = settle(
            pricing,
            [
                Attempt(
                    number=1, outcome="success", usage=result.usage, duration_ms=call.duration_ms
                )
            ],
        )
    await verify_lease(check_lease, guard)
    lexical_tokens = await asyncio.to_thread(lambda: [tokenize(draft.text) for draft in batch])
    async with locked_index(factory, job_id) as rows:
        if rows is None or not rows.active(dispatch, execution):
            return False
        for draft, vector, words in zip(batch, vectors, lexical_tokens, strict=True):
            if (
                draft.document_id != rows.document.id
                or draft.version_id != rows.version.id
                or not draft.source_spans
                or draft.tokens != token_count(draft.text)
                or hashlib.sha256(draft.text.encode()).hexdigest() != draft.sha256
            ):
                raise AppError("CHUNK_SOURCE_INVALID", "片段来源或校验不完整。")
            rows.session.add(
                Chunk(
                    id=draft.id,
                    space_id=rows.space.id,
                    version_id=rows.version.id,
                    ordinal=draft.ordinal,
                    text=draft.text,
                    text_hash=draft.sha256,
                    heading_path=draft.heading_path,
                    locator=draft.locator.model_dump(mode="json"),
                    source_spans=[span.model_dump(mode="json") for span in draft.source_spans],
                    applicable_versions=draft.applicable_versions,
                    tokens=draft.tokens,
                    tokens_json=words,
                    tokenizer_version=TOKENIZER_VERSION,
                    language=draft.language,
                    continued_from=draft.continued_from,
                    parser_version=draft.parser_version,
                    chunker_version=draft.chunker_version,
                    embedding_profile=settings.embedding_profile,
                    embedding=vector,
                )
            )
        rows.job.completed_chunks += len(batch)
        rows.job.heartbeat_at = datetime.now(UTC)
    return True


async def execute_index(
    job_id: UUID,
    generation: int,
    settings: Settings | None = None,
    embedding: EmbeddingClient | None = None,
) -> None:
    load_models()
    configuration = settings or get_settings()
    engine = create_engine(configuration)
    factory = create_session_factory(engine)
    execution = 0
    heartbeat: asyncio.Task[None] | None = None
    guard = asyncio.Lock()
    lease_lost = asyncio.Event()
    try:
        async with engine.connect() as connection:
            acquired = await connection.scalar(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key(job_id)}
            )
            await connection.commit()
            if not acquired:
                return
            try:
                async with locked_index(factory, job_id) as rows:
                    if (
                        rows is None
                        or rows.job.dispatch_generation != generation
                        or rows.job.status not in {"pending", "dispatched"}
                    ):
                        return
                    if rows.document.deleted_at:
                        rows.job.status = "cancelled"
                        rows.version.index_status = "discarded"
                        return
                    rows.job.status = "running"
                    rows.job.execution_generation += 1
                    rows.job.attempts += 1
                    rows.job.total_chunks = rows.job.completed_chunks = 0
                    rows.job.worker_identity = f"{socket.gethostname()}:{os.getpid()}"
                    rows.job.heartbeat_at = datetime.now(UTC)
                    rows.job.last_error = None
                    execution = rows.job.execution_generation
                    rows.version.index_status = "parsing"
                    rows.version.error_code = None
                    version_id, document_id = rows.version.id, rows.document.id
                    tags = rows.version.applicable_versions
                    source = {
                        name: str(getattr(rows.version, name))
                        for name in (
                            "object_key",
                            "sha256",
                            "mime",
                            "parser_version",
                            "chunker_version",
                            "embedding_profile",
                        )
                    }
                    await rows.session.execute(delete(Chunk).where(Chunk.version_id == version_id))
                owner = asyncio.current_task()
                assert owner is not None
                heartbeat = asyncio.create_task(
                    _heartbeat(
                        factory,
                        connection,
                        guard,
                        job_id,
                        generation,
                        execution,
                        configuration.job_heartbeat_seconds,
                        owner,
                        lease_lost,
                    )
                )
                chunks, warnings = await asyncio.to_thread(
                    read_chunks, configuration, source, document_id, version_id, tags
                )
                async with locked_index(factory, job_id) as rows:
                    if rows is None or not rows.active(generation, execution):
                        return
                    rows.job.total_chunks = len(chunks)
                    rows.version.warnings = warnings
                    rows.version.index_status = "embedding"
                client = embedding or EmbeddingClient(configuration)
                for offset in range(0, len(chunks), configuration.index_batch_size):
                    if not await _batch(
                        factory,
                        client,
                        configuration,
                        job_id,
                        generation,
                        execution,
                        chunks[offset : offset + configuration.index_batch_size],
                        connection,
                        guard,
                    ):
                        return
                await verify_lease(connection, guard)
                async with locked_index(factory, job_id) as rows:
                    if rows is None or not rows.active(generation, execution):
                        return
                    count = await rows.session.scalar(
                        select(func.count())
                        .select_from(Chunk)
                        .where(Chunk.version_id == version_id)
                    )
                    if count != len(chunks) or rows.job.completed_chunks != len(chunks):
                        raise AppError("INDEX_INCOMPLETE", "片段或向量不完整。")
                    if rows.space.active_embedding_profile not in {
                        None,
                        configuration.embedding_profile,
                    }:
                        raise AppError("EMBEDDING_PROFILE_MISMATCH", "空间与索引的向量配置不同。")
                    if rows.document.requested_version_id == version_id:
                        active_count = await rows.session.scalar(
                            select(func.count())
                            .select_from(Chunk)
                            .join(Document, Document.current_version_id == Chunk.version_id)
                            .where(
                                Document.space_id == rows.space.id,
                                Document.deleted_at.is_(None),
                                Document.id != document_id,
                            )
                        )
                        if (active_count or 0) + len(chunks) > configuration.max_space_chunks:
                            raise AppError("CHUNK_LIMIT_EXCEEDED", "空间有效索引片段超过上限。")
                        rows.space.active_embedding_profile = configuration.embedding_profile
                        rows.document.current_version_id = version_id
                        rows.space.corpus_revision += 1
                        record(
                            rows.session,
                            actor_id=None,
                            space_id=rows.space.id,
                            action="document.index_activated",
                            resource_type="document_version",
                            resource_id=version_id,
                            details={
                                "job_id": str(job_id),
                                "chunks": count,
                                "corpus_revision": rows.space.corpus_revision,
                            },
                        )
                    rows.version.index_status = "ready"
                    rows.job.status = "succeeded"
                    rows.job.heartbeat_at = datetime.now(UTC)
            except asyncio.CancelledError:
                # A lost lease never grants this executor permission to finish or activate.
                if lease_lost.is_set():
                    return
                raise
            except Exception as error:
                logger.exception("index_execution_failed", extra={"job_id": str(job_id)})
                code = (
                    error.code
                    if isinstance(error, AppError)
                    else "MODEL_TIMEOUT"
                    if isinstance(error, TimeoutError)
                    else "INDEX_FAILED"
                )
                await _failure(factory, job_id, generation, execution, code)
            finally:
                if heartbeat:
                    heartbeat.cancel()
                    with suppress(asyncio.CancelledError):
                        await heartbeat
                if not connection.invalidated:
                    with suppress(Exception):
                        await connection.execute(
                            text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key(job_id)}
                        )
                        await connection.commit()
    finally:
        await engine.dispose()
