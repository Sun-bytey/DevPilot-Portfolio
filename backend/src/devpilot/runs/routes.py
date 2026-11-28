from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from devpilot.auth.dependencies import ActorDep, CurrentDep, KeyDep, SessionDep
from devpilot.runs import approvals, service
from devpilot.runs.schemas import (
    ApprovalDecision,
    ApprovalEdit,
    ApprovalSummary,
    EvidenceDetail,
    RunCreate,
    RunList,
    RunSummary,
    RunTelemetry,
)

router = APIRouter(tags=["runs"])


@router.get("/runs/{run_id}/telemetry", response_model=RunTelemetry)
async def telemetry(run_id: UUID, current: CurrentDep, session: SessionDep) -> RunTelemetry:
    from devpilot.runs.telemetry import get_telemetry

    return await get_telemetry(session, current.user_id, run_id)


@router.post("/runs/{run_id}/retry", response_model=RunSummary)
async def retry(
    run_id: UUID, current: CurrentDep, session: SessionDep, key: KeyDep, request: Request
) -> RunSummary:
    from devpilot.runs.recovery import retry as retry_run

    return await retry_run(session, current.user_id, run_id, key, request.app.state.settings)


@router.get("/runs/{run_id}/events", response_class=StreamingResponse)
async def events(
    run_id: UUID,
    current: CurrentDep,
    request: Request,
    after_seq: Annotated[int, Query(ge=0, le=999999999999)] = 0,
) -> StreamingResponse:
    from devpilot.runs.sse import response

    return await response(request, run_id, after_seq)


@router.post("/conversations/{conversation_id}/runs", response_model=RunSummary, status_code=202)
async def create(
    conversation_id: UUID,
    data: RunCreate,
    current: CurrentDep,
    session: SessionDep,
    key: KeyDep,
    request: Request,
) -> RunSummary:
    return await service.create_run(
        session, current.user_id, conversation_id, data, key, request.app.state.settings
    )


@router.get("/runs/{run_id}", response_model=RunSummary)
async def detail(
    run_id: UUID, current: CurrentDep, session: SessionDep, request: Request
) -> RunSummary:
    async with session.begin():
        await service.get_owned(session, current.user_id, run_id)
    await approvals.expire_waiting(request.app.state.session_factory, run_id)
    return await service.get_run(session, current.user_id, run_id)


@router.patch("/approvals/{approval_id}", response_model=ApprovalSummary)
async def edit_approval(
    approval_id: UUID, data: ApprovalEdit, current: CurrentDep, session: SessionDep
) -> ApprovalSummary:
    return await approvals.edit(session, current.user_id, approval_id, data)


@router.post("/approvals/{approval_id}/decision", response_model=RunSummary)
async def decide_approval(
    approval_id: UUID, data: ApprovalDecision, current: CurrentDep, session: SessionDep, key: KeyDep
) -> RunSummary:
    return await approvals.decide(session, current.user_id, approval_id, data, key)


@router.post("/runs/{run_id}/cancel", response_model=RunSummary)
async def cancel(run_id: UUID, current: CurrentDep, session: SessionDep) -> RunSummary:
    return await approvals.cancel(session, current.user_id, run_id)


@router.get("/spaces/{space_id}/runs", response_model=RunList)
async def listing(
    actor: ActorDep,
    session: SessionDep,
    conversation_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(max_length=256)] = None,
) -> RunList:
    return await service.list_runs(
        session, actor.user_id, actor.space_id, limit, cursor, conversation_id
    )


@router.get("/runs/{run_id}/evidence/{evidence_id}", response_model=EvidenceDetail)
async def evidence(
    run_id: UUID, evidence_id: UUID, current: CurrentDep, session: SessionDep
) -> EvidenceDetail:
    return await service.get_evidence(session, current.user_id, run_id, evidence_id)
