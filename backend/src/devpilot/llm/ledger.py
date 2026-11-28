import hashlib
import json
from time import perf_counter
from uuid import UUID, uuid4

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from devpilot.config import Settings
from devpilot.errors import AppError
from devpilot.llm.client import ChatClient, ModelError, attempt_observer
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.llm.metering import settle, snapshot
from devpilot.llm.models import ModelCall
from devpilot.llm.schemas import ChatMessage, ChatResult, EmbeddingResult, ToolDefinition
from devpilot.llm.usage import Attempt, Usage

Factory = async_sessionmaker[AsyncSession]


async def _start_call(factory: Factory, call: ModelCall) -> None:
    if call.run_id is not None and call.job_id is not None:
        from devpilot.runs.locking import locked_run

        # Match the heartbeat's space/run/job order before checking both foreign keys.
        async with locked_run(factory, call.job_id) as rows:
            if (
                rows is None
                or rows.run.id != call.run_id
                or rows.run.status != "running"
                or rows.job.status != "running"
            ):
                raise AppError("EXECUTION_SUPERSEDED", "任务执行权已变化。")
            rows.session.add(call)
    else:
        async with factory() as session, session.begin():
            session.add(call)


async def recorded_query_embedding(
    factory: Factory,
    settings: Settings,
    client: EmbeddingClient,
    query: str,
    run_id: UUID | None = None,
    job_id: UUID | None = None,
) -> EmbeddingResult:
    cid, started = uuid4(), perf_counter()
    pricing = snapshot(settings, local=True)
    await _start_call(
        factory,
        ModelCall(
            id=cid,
            job_id=job_id,
            run_id=run_id,
            purpose="query_embedding",
            model=settings.embedding_model,
            embedding_profile=settings.embedding_profile,
            request_hash=hashlib.sha256(query.encode()).hexdigest(),
            status="running",
            usage=Usage().model_dump(mode="json"),
            metering=settle(pricing, [Attempt(number=1)]),
        ),
    )
    try:
        result = await client.embed_texts([query], purpose="query")
    except BaseException:
        async with factory() as session, session.begin():
            call = await session.get(ModelCall, cid)
            assert call is not None
            call.status, call.error_code = "failed", "QUERY_EMBEDDING_FAILED"
            call.duration_ms = (perf_counter() - started) * 1000
            call.metering = settle(
                pricing,
                [Attempt(number=1, outcome="transport_error", duration_ms=call.duration_ms)],
            )
        raise
    async with factory() as session, session.begin():
        call = await session.get(ModelCall, cid)
        assert call is not None
        call.status, call.cost_estimate = "succeeded", result.cost
        call.usage, call.duration_ms = (
            result.usage.model_dump(mode="json"),
            (perf_counter() - started) * 1000,
        )
        call.metering = settle(
            pricing,
            [
                Attempt(
                    number=1, outcome="success", usage=result.usage, duration_ms=call.duration_ms
                )
            ],
        )
    return result


async def recorded_completion(
    factory: Factory,
    settings: Settings,
    client: ChatClient,
    messages: list[ChatMessage],
    schema: type[BaseModel] | None,
    *,
    purpose: str,
    prompt_version: str,
    run_id: UUID | None = None,
    job_id: UUID | None = None,
    max_tokens: int = 1200,
    tools: list[ToolDefinition] | None = None,
    max_retries: int | None = None,
    specialist: str | None = None,
) -> ChatResult:
    call_id = uuid4()
    pricing = snapshot(settings, specialist=specialist)
    payload = json.dumps(
        {
            "messages": [item.model_dump(mode="json") for item in messages],
            "tools": [item.model_dump(mode="json") for item in tools or []],
            "response_schema": schema.model_json_schema() if schema else None,
            "max_tokens": max_tokens,
        },
        ensure_ascii=False,
    )
    await _start_call(
        factory,
        ModelCall(
            id=call_id,
            job_id=job_id,
            run_id=run_id,
            purpose=purpose,
            model=settings.llm_model,
            embedding_profile=settings.embedding_profile,
            prompt_version=prompt_version,
            request_hash=hashlib.sha256(payload.encode()).hexdigest(),
            status="running",
            usage=Usage().model_dump(mode="json"),
            metering=settle(pricing, []),
        ),
    )
    started = perf_counter()
    observed: list[Attempt] = []

    async def persist_attempts(attempts: list[Attempt]) -> None:
        observed[:] = attempts
        async with factory() as session, session.begin():
            row = await session.get(ModelCall, call_id)
            assert row is not None
            row.attempts = [item.model_dump(mode="json") for item in attempts]
            row.metering = settle(pricing, attempts)

    observer_token = attempt_observer.set(persist_attempts)
    try:
        result = await client.complete(
            messages,
            response_model=schema,
            max_tokens=max_tokens,
            tools=tools or [],
            max_retries=max_retries,
        )
    except BaseException as error:
        async with factory() as session, session.begin():
            row = await session.get(ModelCall, call_id)
            assert row is not None
            row.status, row.error_code = "failed", "MODEL_INTERRUPTED"
            if isinstance(error, ModelError):
                row.error_code = error.code
                observed[:] = error.attempts or observed
            row.attempts = [attempt.model_dump(mode="json") for attempt in observed]
            row.metering = settle(pricing, observed)
            row.duration_ms = (perf_counter() - started) * 1000
        raise
    finally:
        attempt_observer.reset(observer_token)
    async with factory() as session, session.begin():
        row = await session.get(ModelCall, call_id)
        assert row is not None
        row.status, row.usage = "succeeded", result.usage.model_dump(mode="json")
        row.duration_ms = (perf_counter() - started) * 1000
        row.attempts = [attempt.model_dump(mode="json") for attempt in result.attempts]
        row.metering = settle(
            pricing,
            result.attempts
            or [
                Attempt(
                    number=1, outcome="success", usage=result.usage, duration_ms=row.duration_ms
                )
            ],
        )
    return result
