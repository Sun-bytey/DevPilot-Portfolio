from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from devpilot.auth.dependencies import ActorDep, KeyDep, SessionDep
from devpilot.issues import service
from devpilot.issues.models import IssueStatus, Priority
from devpilot.issues.schemas import (
    AssigneeList,
    CommentCreate,
    CommentList,
    CommentSummary,
    IssueCreate,
    IssueDetail,
    IssueList,
    IssueTransition,
    IssueUpdate,
    RevisionList,
)

router = APIRouter(prefix="/spaces/{space_id}/issues", tags=["issues"])
PageSize = Annotated[int, Query(ge=1, le=100)]
Cursor = Annotated[str | None, Query(max_length=256)]


@router.get("", response_model=IssueList)
async def list_route(
    actor: ActorDep,
    session: SessionDep,
    limit: PageSize = 20,
    cursor: Cursor = None,
    query: Annotated[str | None, Query(max_length=200)] = None,
    status: IssueStatus | None = None,
    priority: Priority | None = None,
    assignee_id: UUID | None = None,
) -> IssueList:
    return await service.list_issues(
        session,
        actor,
        query=query,
        status=status,
        priority=priority,
        assignee_id=assignee_id,
        limit=limit,
        cursor=cursor,
    )


@router.post("", response_model=IssueDetail, status_code=201)
async def create_route(
    data: IssueCreate, actor: ActorDep, session: SessionDep, key: KeyDep
) -> IssueDetail:
    return await service.create_issue(session, actor, data, key)


@router.get("/assignees", response_model=AssigneeList)
async def assignees_route(
    actor: ActorDep, session: SessionDep, limit: PageSize = 20, cursor: Cursor = None
) -> AssigneeList:
    return await service.list_assignees(session, actor, limit=limit, cursor=cursor)


@router.get("/{issue_id}", response_model=IssueDetail)
async def detail_route(issue_id: UUID, actor: ActorDep, session: SessionDep) -> IssueDetail:
    return await service.get_issue(session, actor, issue_id)


@router.patch("/{issue_id}", response_model=IssueDetail)
async def update_route(
    issue_id: UUID, data: IssueUpdate, actor: ActorDep, session: SessionDep
) -> IssueDetail:
    return await service.update_issue(session, actor, issue_id, data)


@router.post("/{issue_id}/transition", response_model=IssueDetail)
async def transition_route(
    issue_id: UUID, data: IssueTransition, actor: ActorDep, session: SessionDep, key: KeyDep
) -> IssueDetail:
    return await service.transition_issue(session, actor, issue_id, data, key)


@router.get("/{issue_id}/revisions", response_model=RevisionList)
async def revisions_route(
    issue_id: UUID,
    actor: ActorDep,
    session: SessionDep,
    limit: PageSize = 20,
    cursor: Annotated[int | None, Query(ge=1)] = None,
) -> RevisionList:
    return await service.list_revisions(session, actor, issue_id, limit=limit, cursor=cursor)


@router.get("/{issue_id}/comments", response_model=CommentList)
async def comments_route(
    issue_id: UUID,
    actor: ActorDep,
    session: SessionDep,
    limit: PageSize = 20,
    cursor: Cursor = None,
) -> CommentList:
    return await service.list_comments(session, actor, issue_id, limit=limit, cursor=cursor)


@router.post("/{issue_id}/comments", response_model=CommentSummary, status_code=201)
async def comment_route(
    issue_id: UUID, data: CommentCreate, actor: ActorDep, session: SessionDep, key: KeyDep
) -> CommentSummary:
    return await service.add_comment(session, actor, issue_id, data, key)
