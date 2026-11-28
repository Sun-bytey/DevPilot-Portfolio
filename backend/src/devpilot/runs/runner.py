import asyncio
import hashlib
import json
import logging
import os
import socket
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import UUID, uuid4

from redis.asyncio import Redis
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from devpilot.agent.validators import validate_analysis
from devpilot.auth.dependencies import ActorContext, resolve_actor
from devpilot.config import Settings, get_settings
from devpilot.db import create_engine, create_session_factory, load_models
from devpilot.errors import AppError
from devpilot.jobs.models import Job
from devpilot.jobs.service import lock_key
from devpilot.knowledge.indexing import verify_lease
from devpilot.llm.client import ChatClient
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.llm.ledger import Factory, recorded_completion
from devpilot.llm.schemas import ChatMessage
from devpilot.retrieval.rerank import PROMPT_PATH as RERANK_PROMPT
from devpilot.retrieval.rerank import rerank
from devpilot.retrieval.schemas import RetrievalConfig, SearchInput
from devpilot.retrieval.service import retrieve, select_context
from devpilot.runs.events import append_event
from devpilot.runs.locking import RunRows, locked_run
from devpilot.runs.models import Evidence, Message
from devpilot.runs.process_lock import ProcessLock
from devpilot.runs.schemas import AnalysisResult
from devpilot.runs.service import available_evidence

PROMPT_PATH = Path(__file__).parents[1] / "agent/prompts/analysis.v2.md"
REPAIR_PROMPT = Path(__file__).parents[1] / "agent/prompts/repair.v1.md"
logger = logging.getLogger(__name__)


def pipeline_snapshot(settings: Settings, mode: str = "rag") -> dict[str, Any]:
    from devpilot.agent.budget import limits
    from devpilot.memory.summarization import snapshot

    if mode in {"single", "multi"}:
        from devpilot.agent.graph import multi_snapshot, single_snapshot

        agent_snapshot = multi_snapshot(settings) if mode == "multi" else single_snapshot(settings)
        return {**agent_snapshot, **snapshot(), "execution_protocol": "dual-lock-v1"}
    return {
        **snapshot(),
        "budget": limits(settings),
        "execution_protocol": "dual-lock-v1",
        "pipeline_version": "fixed-rag-v3",
        "prompt_version": "analysis.v2",
        "prompt_hash": hashlib.sha256(PROMPT_PATH.read_bytes()).hexdigest(),
        "rerank_prompt_hash": hashlib.sha256(RERANK_PROMPT.read_bytes()).hexdigest(),
        "repair_prompt_hash": hashlib.sha256(REPAIR_PROMPT.read_bytes()).hexdigest(),
        "llm_model": settings.llm_model,
        "embedding_profile": settings.embedding_profile,
        "max_output_tokens": str(settings.rag_max_output_tokens),
    }


async def _heartbeat(
    factory: Factory,
    connection: AsyncConnection,
    guard: asyncio.Lock,
    job_id: UUID,
    dispatch: int,
    execution: int,
    settings: Settings,
    owner: asyncio.Task[object],
    lost: asyncio.Event,
    clock: list[float],
) -> None:
    try:
        while True:
            await asyncio.sleep(settings.job_heartbeat_seconds)
            await verify_lease(connection, guard)
            async with locked_run(factory, job_id) as rows:
                if rows is None or not rows.active(dispatch, execution):
                    lost.set()
                    owner.cancel()
                    return
                await resolve_actor(rows.session, rows.run.owner_id, rows.run.space_id)
                tick = monotonic()
                rows.run.active_seconds += tick - clock[0]
                clock[0] = tick
                rows.job.heartbeat_at = datetime.now(UTC)
    except asyncio.CancelledError:
        raise
    except Exception:
        lost.set()
        owner.cancel()


async def _authorized(rows: RunRows) -> ActorContext:
    actor, _ = await resolve_actor(rows.session, rows.run.owner_id, rows.run.space_id)
    evidence, sources = await available_evidence(rows.session, actor, rows.run)
    if any(item.id not in sources for item in evidence):
        raise AppError("SOURCE_UNAVAILABLE", "引用来源已删除或不可访问。")
    from devpilot.memory.summarization import validate_context

    await validate_context(rows)
    return actor


async def _finish_failure(
    factory: Factory,
    jid: UUID,
    generation: int,
    execution: int,
    code: str,
    *,
    recoverable: bool = False,
) -> None:
    async with locked_run(factory, jid) as rows:
        if rows is None or not (
            rows.active(generation, execution)
            or (
                rows.run.status == "queued"
                and rows.job.status in {"pending", "dispatched"}
                and rows.job.dispatch_generation == generation
            )
        ):
            return
        rows.run.status = rows.job.status = "failed"
        rows.run.recoverable = recoverable
        rows.run.error = rows.job.last_error = code[:100]
        from devpilot.runs.approvals import current_approval

        approval = await current_approval(rows.session, rows.run.id)
        if not recoverable and approval and approval.status in {"preparing", "pending", "approved"}:
            approval.status = "superseded"
            approval.decision_at = datetime.now(UTC)
        if code in {"AGENT_BUDGET_EXCEEDED", "TIME_BUDGET_EXCEEDED"}:
            rows.run.result = AnalysisResult(
                status="insufficient_evidence",
                summary="本次任务达到执行限制，已停止。可查看已保存的工具观察与证据。",
                missing_information=["本次分析未完成，请缩小任务范围后重新发起。"],
            ).model_dump(mode="json")
        rows.run.finished_at = rows.job.heartbeat_at = datetime.now(UTC)
        append_event(rows.session, rows.run, "failed", {"code": code[:100]})


async def execute_rag(
    job_id: UUID,
    generation: int,
    settings: Settings | None = None,
    embedding: EmbeddingClient | None = None,
    chat: ChatClient | None = None,
) -> None:
    load_models()
    configuration = settings or get_settings()
    engine = create_engine(configuration)
    factory = create_session_factory(engine)
    redis: Redis = Redis.from_url(
        configuration.redis_url.get_secret_value(), socket_connect_timeout=2, socket_timeout=2
    )
    client = chat or ChatClient(configuration)
    heartbeat: asyncio.Task[None] | None = None
    deadline: asyncio.Timeout | None = None
    lost, guard = asyncio.Event(), asyncio.Lock()
    execution = 0
    clock: list[float] = []
    started, initial_active = monotonic(), 0.0
    try:
        async with factory() as session:
            initial = await session.get(Job, job_id)
            if initial is None or initial.kind != "rag_run":
                return
            rid = initial.resource_id
        async with engine.connect() as lease:
            acquired = await lease.scalar(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key(rid)}
            )
            await lease.commit()
            if not acquired:
                return
            process = ProcessLock(configuration, rid)
            try:
                if not process.acquire():
                    return
                async with locked_run(factory, job_id) as rows:
                    if (
                        rows is None
                        or rows.job.dispatch_generation != generation
                        or rows.job.status not in {"pending", "dispatched"}
                        or rows.run.status != "queued"
                    ):
                        return
                    if any(
                        rows.run.config_snapshot.get(key) != value
                        for key, value in pipeline_snapshot(
                            configuration, rows.run.config_snapshot.get("agent_mode", "rag")
                        ).items()
                    ):
                        rows.run.status = rows.job.status = "failed"
                        rows.run.error = rows.job.last_error = "PIPELINE_VERSION_MISMATCH"
                        rows.run.finished_at = rows.job.heartbeat_at = datetime.now(UTC)
                        append_event(
                            rows.session, rows.run, "failed", {"code": "PIPELINE_VERSION_MISMATCH"}
                        )
                        return
                    initial_active = rows.run.active_seconds
                    started = monotonic()
                    clock.append(started)
                    if initial_active >= configuration.agent_timeout_seconds:
                        raise AppError("TIME_BUDGET_EXCEEDED", "累计活跃执行时间已耗尽。")
                    rows.run.recoverable = False
                    rows.job.status = rows.run.status = "running"
                    rows.job.execution_generation += 1
                    execution = rows.run.execution_generation = rows.job.execution_generation
                    rows.job.attempts += 1
                    rows.run.attempts += 1
                    rows.job.worker_identity = f"{socket.gethostname()}:{os.getpid()}"
                    rows.job.heartbeat_at = datetime.now(UTC)
                    actor = await _authorized(rows)
                    data = SearchInput(
                        query=rows.run.input,
                        product_version=rows.run.config_snapshot["product_version"],
                        config=RetrievalConfig.model_validate(
                            {
                                key: rows.run.config_snapshot[key]
                                for key in ("mode", "top_k", "context_tokens")
                            }
                        ),
                    )
                    manifest = rows.run.corpus_manifest
                    append_event(rows.session, rows.run, "running", {})
                owner = asyncio.current_task()
                assert owner is not None
                heartbeat = asyncio.create_task(
                    _heartbeat(
                        factory,
                        lease,
                        guard,
                        job_id,
                        generation,
                        execution,
                        configuration,
                        owner,
                        lost,
                        clock,
                    )
                )
                remaining = (
                    configuration.agent_timeout_seconds - initial_active - (monotonic() - started)
                )
                deadline = asyncio.timeout(max(0, remaining))
                async with deadline:
                    from devpilot.agent.context import RunExecutionContext
                    from devpilot.memory.summarization import prepare, propose

                    agent_context = RunExecutionContext(
                        factory,
                        configuration,
                        actor,
                        rid,
                        job_id,
                        generation,
                        execution,
                        lease,
                        guard,
                        client,
                        embedding or EmbeddingClient(configuration),
                        redis,
                        manifest,
                        {
                            **rows.run.config_snapshot,
                            "resume_checkpoint": rows.job.recoveries > 0,
                        },
                    )
                    agent_context.conversation_context = await prepare(agent_context)
                    if rows.run.config_snapshot.get("agent_mode") in {"single", "multi"}:
                        from devpilot.agent.graph import execute_graph

                        answer = await execute_graph(agent_context, rows.run.input)
                        if answer is None:
                            return
                    else:
                        result = await retrieve(
                            factory,
                            actor,
                            data,
                            configuration,
                            embedding or EmbeddingClient(configuration),
                            redis,
                            manifest,
                            run_id=rid,
                            job_id=job_id,
                        )
                        await verify_lease(lease, guard)
                        if data.config.mode == "hybrid_rerank":
                            result = await rerank(
                                result,
                                data.query,
                                factory,
                                configuration,
                                client,
                                run_id=rid,
                                job_id=job_id,
                            )
                        context = select_context(result, data)
                        async with locked_run(factory, job_id) as rows:
                            if rows is None or not rows.active(generation, execution):
                                return
                            await _authorized(rows)
                            for number, source in enumerate(context.hits, 1):
                                existing = await rows.session.scalar(
                                    select(Evidence).where(
                                        Evidence.run_id == rid, Evidence.label == f"E{number}"
                                    )
                                )
                                if existing:
                                    if (
                                        existing.source_id != source.chunk_id
                                        or existing.content_hash != source.content_hash
                                    ):
                                        raise AppError(
                                            "EVIDENCE_SCOPE_CHANGED", "恢复检索与原证据不一致。"
                                        )
                                    continue
                                rows.session.add(
                                    Evidence(
                                        id=uuid4(),
                                        run_id=rid,
                                        label=f"E{number}",
                                        source_id=source.chunk_id,
                                        version_id=source.version_id,
                                        source_revision=source.version_no,
                                        locator=source.locator,
                                        excerpt=source.excerpt,
                                        content_hash=source.content_hash,
                                    )
                                )
                            await rows.session.flush()
                            await _authorized(rows)
                            append_event(
                                rows.session,
                                rows.run,
                                "retrieved",
                                {
                                    "count": len(context.hits),
                                    "warnings": context.warnings,
                                    "cache_hit": context.cache_hit,
                                },
                            )
                        if not context.hits:
                            answer = AnalysisResult(
                                status="insufficient_evidence",
                                summary="当前业务版本没有可用资料，无法给出项目事实。",
                                missing_information=["需要可见且已完成索引的相关资料。"],
                            )
                        else:
                            evidence_data = [
                                {"evidence_id": f"E{number}", **source.model_dump(mode="json")}
                                for number, source in enumerate(context.hits, 1)
                            ]
                            messages = [
                                ChatMessage(
                                    role="system", content=PROMPT_PATH.read_text(encoding="utf-8")
                                ),
                                ChatMessage(
                                    role="user",
                                    content=json.dumps(
                                        {
                                            "question": data.query,
                                            "product_version": data.product_version,
                                            "sources": evidence_data,
                                        },
                                        ensure_ascii=False,
                                    ),
                                ),
                            ]
                            labels = {f"E{number}" for number in range(1, len(context.hits) + 1)}
                            repair_reason = ""
                            for attempt in range(2):
                                await verify_lease(lease, guard)
                                async with locked_run(factory, job_id) as rows:
                                    if rows is None or not rows.active(generation, execution):
                                        return
                                    await _authorized(rows)
                                    if attempt:
                                        append_event(
                                            rows.session,
                                            rows.run,
                                            "repairing",
                                            {"attempt": 1, "reason": repair_reason},
                                        )
                                try:
                                    reply = await recorded_completion(
                                        factory,
                                        configuration,
                                        client,
                                        agent_context.with_context(messages),
                                        AnalysisResult,
                                        purpose="rag_answer" if attempt == 0 else "rag_repair",
                                        prompt_version="analysis.v2"
                                        if attempt == 0
                                        else "repair.v1",
                                        run_id=rid,
                                        job_id=job_id,
                                        max_tokens=configuration.rag_max_output_tokens,
                                    )
                                    answer = AnalysisResult.model_validate(reply.structured)
                                    validate_analysis(answer, labels)
                                    break
                                except AppError as error:
                                    if attempt or error.code not in {
                                        "INVALID_CITATION",
                                        "UNSUPPORTED_ANSWER",
                                        "MODEL_SCHEMA_INVALID",
                                    }:
                                        raise
                                    repair_reason = error.code
                                    messages.append(
                                        ChatMessage(
                                            role="user",
                                            content=REPAIR_PROMPT.read_text(encoding="utf-8")
                                            + json.dumps(
                                                {
                                                    "validation_error": error.code,
                                                    "allowed_evidence_ids": sorted(labels),
                                                }
                                            ),
                                        )
                                    )
                        await propose(agent_context, data.query)
                    await verify_lease(lease, guard)
                    async with locked_run(factory, job_id) as rows:
                        if rows is None or not rows.active(generation, execution):
                            return
                        await _authorized(rows)
                        assert answer is not None
                        rows.run.result = answer.model_dump(mode="json")
                        rows.run.status = rows.job.status = "succeeded"
                        rows.run.finished_at = rows.job.heartbeat_at = datetime.now(UTC)
                        rows.session.add(
                            Message(
                                conversation_id=rows.run.conversation_id,
                                run_id=rid,
                                role="assistant",
                                content=answer.summary,
                            )
                        )
                        append_event(
                            rows.session, rows.run, "succeeded", {"answer_status": answer.status}
                        )
            except asyncio.CancelledError:
                if lost.is_set():
                    async with locked_run(factory, job_id) as cancelled:
                        if cancelled and cancelled.run.status == "cancelling":
                            from devpilot.runs.approvals import cancel_rows

                            await cancel_rows(cancelled)
                            return
                    await _finish_failure(
                        factory,
                        job_id,
                        generation,
                        execution,
                        "EXECUTION_INTERRUPTED",
                        recoverable=True,
                    )
                    return
                raise
            except Exception as error:
                logger.exception("rag_execution_failed", extra={"run_id": str(rid)})
                from sqlalchemy.exc import DBAPIError

                from devpilot.llm.client import ModelError

                code = error.code if isinstance(error, AppError) else "RAG_FAILED"
                if deadline is not None and deadline.expired():
                    code = "TIME_BUDGET_EXCEEDED"
                elif isinstance(error, TimeoutError):
                    code = "MODEL_TIMEOUT"
                elif isinstance(error, DBAPIError):
                    code = "INFRASTRUCTURE_UNAVAILABLE"
                recoverable = (
                    code in {"MODEL_TIMEOUT", "INFRASTRUCTURE_UNAVAILABLE", "MCP_TRANSPORT_LOST"}
                    or isinstance(error, ModelError)
                    and error.retryable
                )
                await _finish_failure(
                    factory, job_id, generation, execution, code, recoverable=recoverable
                )
            finally:
                if heartbeat:
                    heartbeat.cancel()
                    with suppress(asyncio.CancelledError):
                        await heartbeat
                if clock:
                    with suppress(Exception):
                        async with locked_run(factory, job_id) as final_rows:
                            if final_rows and final_rows.run.execution_generation == execution:
                                final_rows.run.active_seconds += monotonic() - clock[0]
                                if final_rows.run.status == "cancelling":
                                    from devpilot.runs.approvals import cancel_rows

                                    await cancel_rows(final_rows)
                process.close()
                if not lease.invalidated:
                    with suppress(Exception):
                        await lease.execute(
                            text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key(rid)}
                        )
                        await lease.commit()
    finally:
        if chat is None:
            await client.aclose()
        await redis.aclose()
        await engine.dispose()


async def fail_stale_runs(settings: Settings) -> None:
    from devpilot.runs.recovery import recover_runs

    await recover_runs(settings)
