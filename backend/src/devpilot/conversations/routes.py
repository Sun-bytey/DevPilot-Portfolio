from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from devpilot.auth.dependencies import ActorDep, CurrentDep, KeyDep, SessionDep
from devpilot.conversations import service
from devpilot.conversations.schemas import (
    ContextClear,
    ConversationCreate,
    ConversationDetail,
    ConversationList,
    ConversationSummary,
    ConversationUpdate,
)

router = APIRouter(tags=["conversations"])


@router.post(
    "/spaces/{space_id}/conversations", response_model=ConversationSummary, status_code=201
)
async def create(
    data: ConversationCreate, actor: ActorDep, session: SessionDep, key: KeyDep
) -> ConversationSummary:
    return await service.create(session, actor, data, key)


@router.get("/spaces/{space_id}/conversations", response_model=ConversationList)
async def listing(
    actor: ActorDep,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(max_length=256)] = None,
) -> ConversationList:
    return await service.list_conversations(session, actor, limit, cursor)


@router.get("/conversations/{conversation_id}", response_model=ConversationDetail)
async def detail(
    conversation_id: UUID,
    current: CurrentDep,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(max_length=256)] = None,
) -> ConversationDetail:
    return await service.detail(session, current.user_id, conversation_id, limit, cursor)


@router.patch("/conversations/{conversation_id}", response_model=ConversationSummary)
async def update(
    conversation_id: UUID, data: ConversationUpdate, current: CurrentDep, session: SessionDep
) -> ConversationSummary:
    return await service.update(session, current.user_id, conversation_id, data)


@router.post("/conversations/{conversation_id}/clear-context", response_model=ConversationSummary)
async def clear_context(
    conversation_id: UUID, data: ContextClear, current: CurrentDep, session: SessionDep, key: KeyDep
) -> ConversationSummary:
    return await service.clear_context(session, current.user_id, conversation_id, data, key)
