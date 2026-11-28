from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from devpilot.auth.dependencies import ActorDep, KeyDep, SessionDep
from devpilot.memory import service
from devpilot.memory.schemas import (
    MemoryCreate,
    MemoryDecision,
    MemoryList,
    MemorySummary,
    MemoryUpdate,
)

router = APIRouter(tags=["memories"])


@router.get("/spaces/{space_id}/memories", response_model=MemoryList)
async def listing(
    actor: ActorDep,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(max_length=256)] = None,
) -> MemoryList:
    return await service.list_memories(session, actor, limit, cursor)


@router.post("/spaces/{space_id}/memories", response_model=MemorySummary, status_code=201)
async def create(
    data: MemoryCreate, actor: ActorDep, session: SessionDep, key: KeyDep
) -> MemorySummary:
    return await service.create(session, actor, data, key)


@router.patch("/spaces/{space_id}/memories/{memory_id}", response_model=MemorySummary)
async def update(
    memory_id: UUID, data: MemoryUpdate, actor: ActorDep, session: SessionDep
) -> MemorySummary:
    return await service.change(session, actor, memory_id, data.expected_revision, "edit", data)


@router.post("/spaces/{space_id}/memories/{memory_id}/confirm", response_model=MemorySummary)
async def confirm(
    memory_id: UUID, data: MemoryDecision, actor: ActorDep, session: SessionDep
) -> MemorySummary:
    return await service.change(session, actor, memory_id, data.expected_revision, "confirm")


@router.delete("/spaces/{space_id}/memories/{memory_id}", response_model=MemorySummary)
async def delete(
    memory_id: UUID,
    actor: ActorDep,
    session: SessionDep,
    expected_revision: Annotated[int, Query(ge=1)],
) -> MemorySummary:
    return await service.change(session, actor, memory_id, expected_revision, "delete")
