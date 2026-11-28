from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from devpilot.jobs.models import Job
from devpilot.knowledge.models import Document, DocumentVersion
from devpilot.llm.metering import amount
from devpilot.llm.models import ModelCall
from devpilot.llm.usage import Usage
from devpilot.runs.models import RunEvent, ToolObservation
from devpilot.runs.schemas import CostSummary, ModelCallSummary, RunTelemetry, ToolTrace
from devpilot.runs.service import available_evidence, get_owned


def present_call(call: ModelCall, *, finished: bool = False) -> ModelCallSummary:
    metering = call.metering or {}
    attempts = metering.get(
        "attempts",
        [
            {**item, "cost_estimate": None, "unknown_reason": "LEGACY_METERING"}
            for item in call.attempts or []
        ],
    )
    unknown = metering.get("unknown_reason")
    if call.metering is None:
        unknown = "LEGACY_METERING"
    elif metering.get("cost_estimate") is None and not unknown:
        unknown = next(
            (item.get("unknown_reason") for item in attempts if item.get("cost_estimate") is None),
            "ATTEMPTS_UNAVAILABLE",
        )
    return ModelCallSummary(
        id=call.id,
        purpose=call.purpose,
        model=call.model,
        provider=metering.get("provider"),
        specialist=metering.get("specialist"),
        status="unfinalized" if finished and call.status == "running" else call.status,
        prompt_version=call.prompt_version,
        created_at=call.created_at,
        duration_ms=call.duration_ms,
        error_code=call.error_code,
        usage=Usage.model_validate(call.usage),
        price=metering.get("price"),
        attempts=attempts,
        cost_estimate=metering.get("cost_estimate"),
        known_cost_subtotal=metering.get("known_cost_subtotal", amount(Decimal(0))),
        unknown_reason=unknown,
    )


def summarize(calls: list[ModelCallSummary]) -> CostSummary:
    known = sum((Decimal(call.known_cost_subtotal) for call in calls), Decimal(0))
    unknown = sum(call.cost_estimate is None for call in calls)
    attempts = [attempt for call in calls for attempt in call.attempts]
    usages = [attempt.usage for attempt in attempts]
    usages.extend(call.usage for call in calls if not call.attempts)
    return CostSummary(
        call_count=len(calls),
        recorded_attempts=len(attempts),
        unknown_calls=unknown,
        cost_estimate=amount(known) if not unknown else None,
        known_cost_subtotal=amount(known),
        known_input_tokens=sum(item.input_tokens or 0 for item in usages),
        known_output_tokens=sum(item.output_tokens or 0 for item in usages),
        unknown_usage_attempts=sum(
            item.input_tokens is None or item.output_tokens is None for item in usages
        ),
    )


def tool_traces(
    events: list[RunEvent], observations: list[ToolObservation], *, hidden: bool, status: str
) -> list[ToolTrace]:
    rows: dict[str, ToolTrace] = {}
    starts: dict[str, Any] = {}
    saved = {item.call_id: item for item in observations}
    for event in events:
        data = event.payload
        if event.type not in {"tool_started", "tool_completed", "tool_retry"}:
            continue
        cid = data["call_id"]
        row = rows.setdefault(cid, ToolTrace(call_id=cid, name=data["name"], status="running"))
        row.specialist = data.get("specialist") or (
            "research"
            if cid.startswith("multi:research:")
            else "analysis"
            if cid.startswith("multi:analysis:")
            else None
        )
        if event.type == "tool_started":
            starts.setdefault(cid, event.created_at)
        elif event.type == "tool_retry":
            row.retries += 1
        else:
            row.replays += int(bool(data.get("replayed")))
            observation = saved.get(cid)
            ok = observation.result["ok"] if observation else data.get("ok")
            row.status = "succeeded" if ok is True else "failed" if ok is False else "unknown"
            row.error_code = data.get("error_code")
            if row.duration_ms is None and cid in starts:
                row.duration_ms = max(0, (event.created_at - starts[cid]).total_seconds() * 1000)
    for cid, observation in saved.items():
        row = rows.setdefault(
            cid,
            ToolTrace(
                call_id=cid,
                name=observation.name,
                status="succeeded" if observation.result["ok"] else "failed",
            ),
        )
        if not hidden:
            row.arguments, row.result = observation.arguments, observation.result
        if observation.result.get("error"):
            row.error_code = observation.result["error"]["code"]
    for row in rows.values():
        if row.status == "running" and status not in {"queued", "running", "cancelling"}:
            row.status = "interrupted"
    for event in events:
        if event.type == "issue.created":
            rows["system:approved_issue"] = ToolTrace(
                call_id="system:approved_issue", name="create_approved_issue", status="succeeded"
            )
    return list(rows.values())


async def get_telemetry(session: AsyncSession, user_id: UUID, rid: UUID) -> RunTelemetry:
    async with session.begin():
        run, actor = await get_owned(session, user_id, rid)
        evidence, sources = await available_evidence(session, actor, run)
        hidden = any(item.id not in sources for item in evidence)
        calls = [
            present_call(call, finished=run.status not in {"running", "queued", "cancelling"})
            for call in await session.scalars(
                select(ModelCall)
                .where(ModelCall.run_id == rid)
                .order_by(ModelCall.created_at, ModelCall.id)
            )
        ]
        version_ids = [UUID(value) for value in run.corpus_manifest["version_ids"]]
        visible = list(
            await session.scalars(
                select(DocumentVersion.id)
                .join(Document, Document.id == DocumentVersion.document_id)
                .where(
                    Document.space_id == actor.space_id,
                    Document.deleted_at.is_(None),
                    DocumentVersion.id.in_(version_ids),
                )
            )
        )
        hidden = hidden or len(visible) != len(version_ids)
        indexed = [
            present_call(call)
            for call in await session.scalars(
                select(ModelCall)
                .join(Job, Job.id == ModelCall.job_id)
                .where(
                    Job.kind == "document_index",
                    Job.space_id == actor.space_id,
                    Job.resource_id.in_(visible),
                )
            )
        ]
        events = list(
            await session.scalars(
                select(RunEvent).where(RunEvent.run_id == rid).order_by(RunEvent.seq)
            )
        )
        observations = list(
            await session.scalars(
                select(ToolObservation)
                .where(ToolObservation.run_id == rid)
                .order_by(ToolObservation.created_at, ToolObservation.id)
            )
        )
        return RunTelemetry(
            run_id=rid,
            summary=summarize(calls),
            model_calls=calls,
            tools=tool_traces(events, observations, hidden=hidden, status=run.status),
            indexing=summarize(indexed),
            visible_index_versions=len(visible),
            hidden_index_versions=len(version_ids) - len(visible),
            source_unavailable=hidden,
        )
