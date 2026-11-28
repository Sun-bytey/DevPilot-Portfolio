from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from devpilot.auth.dependencies import ActorDep, CurrentDep, KeyDep, SessionDep
from devpilot.spaces import service
from devpilot.spaces.schemas import (
    ExpectedRevision,
    MemberCreate,
    MemberList,
    MemberSummary,
    MemberUpdate,
    OwnerTransfer,
    SpaceCreate,
    SpaceList,
    SpaceSummary,
    SpaceUpdate,
)

router = APIRouter(prefix="/spaces", tags=["spaces"])
PageSize = Annotated[int, Query(ge=1, le=100)]
Cursor = Annotated[str | None, Query(max_length=256)]


@router.get("", response_model=SpaceList)
async def list_route(
    current: CurrentDep, session: SessionDep, limit: PageSize = 20, cursor: Cursor = None
) -> SpaceList:
    return await service.list_spaces(session, current.user_id, limit=limit, cursor=cursor)


@router.post("", response_model=SpaceSummary, status_code=201)
async def create_route(
    data: SpaceCreate, current: CurrentDep, session: SessionDep, key: KeyDep
) -> SpaceSummary:
    return await service.create_space(session, current.user_id, data, key)


@router.get("/{space_id}", response_model=SpaceSummary)
async def detail_route(actor: ActorDep, session: SessionDep) -> SpaceSummary:
    return await service.get_space(session, actor)


@router.patch("/{space_id}", response_model=SpaceSummary)
async def update_route(data: SpaceUpdate, actor: ActorDep, session: SessionDep) -> SpaceSummary:
    return await service.update_space(session, actor, data)


@router.get("/{space_id}/members", response_model=MemberList)
async def members_route(
    actor: ActorDep, session: SessionDep, limit: PageSize = 20, cursor: Cursor = None
) -> MemberList:
    return await service.list_members(session, actor, limit=limit, cursor=cursor)


@router.post("/{space_id}/members", response_model=MemberSummary, status_code=201)
async def add_route(
    data: MemberCreate, actor: ActorDep, session: SessionDep, key: KeyDep
) -> MemberSummary:
    return await service.add_member(session, actor, data, key)


@router.patch("/{space_id}/members/{user_id}", response_model=MemberSummary)
async def member_update_route(
    user_id: UUID, data: MemberUpdate, actor: ActorDep, session: SessionDep
) -> MemberSummary:
    result = await service.change_member(session, actor, user_id, data)
    assert result is not None
    return result


@router.delete("/{space_id}/members/{user_id}", status_code=204)
async def remove_route(
    user_id: UUID,
    actor: ActorDep,
    session: SessionDep,
    expected_revision: Annotated[int, Query(ge=1)],
) -> None:
    await service.change_member(
        session, actor, user_id, ExpectedRevision(expected_revision=expected_revision), remove=True
    )


@router.post("/{space_id}/archive", response_model=SpaceSummary)
async def archive_route(
    data: ExpectedRevision, actor: ActorDep, session: SessionDep, key: KeyDep
) -> SpaceSummary:
    return await service.archive_space(session, actor, data, key)


@router.post("/{space_id}/transfer-owner", response_model=SpaceSummary)
async def transfer_route(
    data: OwnerTransfer, actor: ActorDep, session: SessionDep, key: KeyDep
) -> SpaceSummary:
    return await service.transfer_owner(session, actor, data, key)
