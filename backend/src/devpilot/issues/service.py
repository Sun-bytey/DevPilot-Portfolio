from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from devpilot.audit.service import record
from devpilot.auth.dependencies import ActorContext, resolve_actor
from devpilot.auth.models import User
from devpilot.errors import AppError
from devpilot.idempotency import begin_action, finish_action
from devpilot.issues.models import Issue, IssueComment, IssueRevision, IssueStatus, Priority
from devpilot.issues.schemas import (
    AssigneeList,
    AssigneeOption,
    CommentCreate,
    CommentList,
    CommentSummary,
    IssueCreate,
    IssueDetail,
    IssueList,
    IssueSnapshot,
    IssueSummary,
    IssueTransition,
    IssueUpdate,
    RevisionList,
    RevisionSummary,
)
from devpilot.pagination import decode_cursor, encode_cursor
from devpilot.spaces.models import Role, Space, SpaceMember

TRANSITIONS: dict[IssueStatus, set[IssueStatus]] = {
    IssueStatus.OPEN: {IssueStatus.IN_PROGRESS},
    IssueStatus.IN_PROGRESS: {IssueStatus.RESOLVED},
    IssueStatus.RESOLVED: {IssueStatus.CLOSED, IssueStatus.OPEN},
    IssueStatus.CLOSED: {IssueStatus.OPEN},
}


async def create_from_approval(
    context: Any,
    group: str,
    *,
    approval_id: UUID | None = None,
    approved_payload_hash: str | None = None,
) -> dict[str, str]:
    """Own the transaction: create the approved payload and commit the entire receipt once."""
    if getattr(context, "specialist_role", None):
        raise AppError("SPECIALIST_TOOL_NOT_ALLOWED", "子任务不能创建工单。", status_code=403)
    from devpilot.runs.approvals import context_error, current_approval, normalize, payload_hash
    from devpilot.runs.events import append_event
    from devpilot.runs.locking import locked_run
    from devpilot.runs.models import Message
    from devpilot.runs.schemas import AnalysisResult, IssueDraft, IssueReceipt

    await context.verify_execution_lease()
    async with locked_run(context.factory, context.job_id) as rows:
        if rows is None:
            raise AppError("RESOURCE_NOT_FOUND", "运行不存在。", status_code=404)
        approval = await current_approval(rows.session, rows.run.id)
        if approval is None or str(approval.approval_group_id) != group:
            raise AppError("APPROVAL_STATE_INVALID", "批准组与运行不一致。")
        if (approval_id is not None or approved_payload_hash is not None) and (
            approval.id != approval_id or approval.payload_hash != approved_payload_hash
        ):
            raise AppError(
                "MCP_APPROVAL_SCOPE_INVALID", "MCP写能力与批准载荷不匹配。", status_code=403
            )
        if rows.run.status == "succeeded" and approval.status == "executed":
            existing = await rows.session.scalar(
                select(Issue).where(Issue.source_approval_id == approval.id)
            )
            assert existing is not None
            return {
                "issue_id": str(existing.id),
                "issue_no": existing.issue_no,
                "approval_id": str(approval.id),
            }
        if not rows.active(context.dispatch, context.execution) or approval.status != "approved":
            raise AppError("EXECUTION_SUPERSEDED", "本任务没有有效批准或执行权。")
        if await context_error(rows, approval):
            return {}
        if (
            approval.approved_by != rows.run.owner_id
            or payload_hash(approval.payload) != approval.payload_hash
        ):
            raise AppError("APPROVAL_PAYLOAD_INVALID", "批准载荷不一致。")
        normalized = normalize(IssueDraft.model_validate(approval.payload))
        if normalized != approval.payload:
            raise AppError("APPROVAL_PAYLOAD_INVALID", "批准载荷不符合规范。")
        actor, space = await resolve_actor(rows.session, rows.run.owner_id, rows.run.space_id)
        _writable(actor, space)
        data = IssueCreate(
            title=normalized["title"],
            description=normalized["description"],
            reproduction_steps=normalized["steps"],
            acceptance_criteria=normalized["criteria"],
            priority=Priority(normalized["priority"]),
        )
        issue = Issue(
            id=uuid4(),
            space_id=space.id,
            creator_id=actor.user_id,
            **data.model_dump(),
            source_approval_id=approval.id,
            details={"origin": "agent", "seed_key": None},
        )
        rows.session.add(issue)
        await _revision(rows.session, issue, actor, "create")
        approval.status, approval.issue_id = "executed", issue.id
        receipt = IssueReceipt(issue_id=issue.id, issue_no=issue.issue_no, approval_id=approval.id)
        answer = AnalysisResult.model_validate(rows.run.result)
        answer.issue_draft = IssueDraft.model_validate(approval.payload)
        answer.issue_receipt = receipt
        answer.summary = "已按你批准的内容创建工单 " + issue.issue_no + "。"
        rows.run.result = answer.model_dump(mode="json")
        rows.run.status = rows.job.status = "succeeded"
        rows.run.finished_at = rows.job.heartbeat_at = datetime.now(UTC)
        rows.session.add(
            Message(
                conversation_id=rows.run.conversation_id,
                run_id=rows.run.id,
                role="assistant",
                content=answer.summary,
            )
        )
        append_event(
            rows.session,
            rows.run,
            "issue.created",
            receipt.model_dump(mode="json"),
            event_key="issue.created:" + str(approval.id),
        )
        append_event(
            rows.session,
            rows.run,
            "succeeded",
            {"issue_no": issue.issue_no},
            event_key="run.completed",
        )
        return {key: str(value) for key, value in receipt.model_dump().items()}


def _can_edit(actor: ActorContext, issue: Issue) -> bool:
    return actor.role in {Role.OWNER, Role.MAINTAINER} or (
        actor.role == Role.MEMBER and actor.user_id in {issue.creator_id, issue.assignee_id}
    )


def _writable(actor: ActorContext, space: Space, issue: Issue | None = None) -> None:
    if actor.role == Role.VIEWER or (issue is not None and not _can_edit(actor, issue)):
        raise AppError("PERMISSION_DENIED", "你没有执行此工单操作的权限。", status_code=403)
    if space.archived_at is not None:
        raise AppError("SPACE_ARCHIVED", "空间已归档，工单只能查看。", status_code=409)


def _check_revision(issue: Issue, expected: int) -> None:
    if issue.revision != expected:
        raise AppError(
            "REVISION_CONFLICT",
            "工单已被更新，请重新加载后确认修改。",
            status_code=409,
            details={"current_revision": issue.revision},
        )


async def _get(
    session: AsyncSession, space_id: UUID, issue_id: UUID, *, lock: bool = False
) -> Issue:
    query = select(Issue).where(Issue.id == issue_id, Issue.space_id == space_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    issue = await session.scalar(query)
    if issue is None:
        raise AppError("RESOURCE_NOT_FOUND", "工单不存在或你没有访问权限。", status_code=404)
    return issue


async def _assignee(session: AsyncSession, space_id: UUID, user_id: UUID | None) -> None:
    if user_id is None:
        return
    valid = await session.scalar(
        select(SpaceMember.user_id)
        .join(User)
        .where(
            SpaceMember.space_id == space_id,
            SpaceMember.user_id == user_id,
            User.is_active.is_(True),
        )
    )
    if valid is None:
        raise AppError("INVALID_ASSIGNEE", "负责人必须是当前空间的有效成员。", status_code=400)


def _snapshot(issue: Issue) -> IssueSnapshot:
    return IssueSnapshot.model_validate(
        {
            "id": issue.id,
            "space_id": issue.space_id,
            "issue_no": issue.issue_no,
            "title": issue.title,
            "description": issue.description,
            "reproduction_steps": issue.reproduction_steps,
            "acceptance_criteria": issue.acceptance_criteria,
            "priority": issue.priority,
            "status": issue.status,
            "creator_id": issue.creator_id,
            "assignee_id": issue.assignee_id,
            "source_approval_id": issue.source_approval_id,
            "metadata": issue.details,
            "revision": issue.revision,
            "created_at": issue.created_at,
            "updated_at": issue.updated_at,
        }
    )


def _detail(issue: Issue, actor: ActorContext, space: Space) -> IssueDetail:
    return IssueDetail(
        **_snapshot(issue).model_dump(),
        can_edit=space.archived_at is None and _can_edit(actor, issue),
        can_comment=space.archived_at is None and actor.role != Role.VIEWER,
        observed_at=datetime.now(UTC),
    )


async def _revision(
    session: AsyncSession,
    issue: Issue,
    actor: ActorContext,
    action: Literal["create", "update", "transition"],
    reason: str | None = None,
) -> None:
    await session.flush()
    session.add(
        IssueRevision(
            issue_id=issue.id,
            revision=issue.revision,
            snapshot=_snapshot(issue).model_dump(mode="json"),
            actor_id=actor.user_id,
            action=action,
            reason=reason,
        )
    )
    record(
        session,
        actor_id=actor.user_id,
        space_id=issue.space_id,
        action=f"issue.{action}",
        resource_type="issue",
        resource_id=issue.id,
        details={"issue_no": issue.issue_no, "revision": issue.revision, "status": issue.status},
    )


async def create_issue(
    session: AsyncSession,
    actor: ActorContext,
    data: IssueCreate,
    key: str,
    *,
    origin: Literal["manual", "seed"] = "manual",
    seed_key: str | None = None,
) -> IssueDetail:
    scope = f"space.{actor.space_id}.issue.create"
    async with session.begin():
        request_hash, stored = await begin_action(
            session,
            actor.user_id,
            scope,
            key,
            {"fields": data.model_dump(mode="json"), "origin": origin, "seed_key": seed_key},
        )
        current, space = await resolve_actor(session, actor.user_id, actor.space_id, lock=True)
        if current.role == Role.VIEWER:
            _writable(current, space)
        if stored:
            await _get(session, actor.space_id, stored.resource_id)
            return IssueDetail.model_validate(stored.response_body)
        _writable(current, space)
        if origin == "seed":
            if not seed_key or len(seed_key) > 64:
                raise AppError("INVALID_SEED_KEY", "样例工单需要稳定的来源标识。", status_code=422)
            existing = await session.scalar(
                select(Issue).where(
                    Issue.space_id == space.id,
                    Issue.details["origin"].astext == "seed",
                    Issue.details["seed_key"].astext == seed_key,
                )
            )
            if existing is not None:
                return _detail(existing, current, space)
        await _assignee(session, space.id, data.assignee_id)
        issue = Issue(
            id=uuid4(),
            space_id=space.id,
            creator_id=current.user_id,
            **data.model_dump(),
            details={"origin": origin, "seed_key": seed_key},
        )
        session.add(issue)
        await _revision(session, issue, current, "create")
        result = _detail(issue, current, space)
        finish_action(
            session,
            current.user_id,
            scope,
            key,
            request_hash,
            issue.id,
            result.model_dump(mode="json"),
            201,
        )
        return result


async def list_issues(
    session: AsyncSession,
    actor: ActorContext,
    *,
    query: str | None,
    status: IssueStatus | None,
    priority: Priority | None,
    assignee_id: UUID | None,
    limit: int,
    cursor: str | None,
) -> IssueList:
    async with session.begin():
        current, space = await resolve_actor(session, actor.user_id, actor.space_id)
        statement = select(Issue).where(Issue.space_id == space.id)
        if query:
            pattern = (
                "%"
                + query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                + "%"
            )
            statement = statement.where(
                or_(
                    Issue.title.ilike(pattern, escape="\\"),
                    Issue.description.ilike(pattern, escape="\\"),
                    Issue.issue_no.ilike(pattern, escape="\\"),
                )
            )
        if status:
            statement = statement.where(Issue.status == status)
        if priority:
            statement = statement.where(Issue.priority == priority)
        if assignee_id:
            statement = statement.where(Issue.assignee_id == assignee_id)
        if cursor:
            statement = statement.where(tuple_(Issue.created_at, Issue.id) < decode_cursor(cursor))
        rows = list(
            await session.scalars(
                statement.order_by(Issue.created_at.desc(), Issue.id.desc()).limit(limit + 1)
            )
        )
        return IssueList(
            items=[
                IssueSummary.model_validate(_detail(issue, current, space).model_dump())
                for issue in rows[:limit]
            ],
            next_cursor=encode_cursor(rows[limit - 1].created_at, rows[limit - 1].id)
            if len(rows) > limit
            else None,
        )


async def get_issue(session: AsyncSession, actor: ActorContext, issue_id: UUID) -> IssueDetail:
    async with session.begin():
        current, space = await resolve_actor(session, actor.user_id, actor.space_id)
        return _detail(await _get(session, space.id, issue_id), current, space)


async def update_issue(
    session: AsyncSession,
    actor: ActorContext,
    issue_id: UUID,
    data: IssueUpdate,
) -> IssueDetail:
    async with session.begin():
        current, space = await resolve_actor(session, actor.user_id, actor.space_id, lock=True)
        issue = await _get(session, space.id, issue_id, lock=True)
        _writable(current, space, issue)
        _check_revision(issue, data.expected_revision)
        await _assignee(session, space.id, data.assignee_id)
        for name, value in data.model_dump(exclude={"expected_revision"}).items():
            setattr(issue, name, value)
        issue.revision += 1
        issue.updated_at = datetime.now(UTC)
        await _revision(session, issue, current, "update")
        return _detail(issue, current, space)


async def transition_issue(
    session: AsyncSession,
    actor: ActorContext,
    issue_id: UUID,
    data: IssueTransition,
    key: str,
) -> IssueDetail:
    scope = f"space.{actor.space_id}.issue.{issue_id}.transition"
    async with session.begin():
        request_hash, stored = await begin_action(
            session, actor.user_id, scope, key, data.model_dump(mode="json")
        )
        current, space = await resolve_actor(session, actor.user_id, actor.space_id, lock=True)
        issue = await _get(session, space.id, issue_id, lock=True)
        if not _can_edit(current, issue):
            _writable(current, space, issue)
        if stored:
            return IssueDetail.model_validate(stored.response_body)
        _writable(current, space, issue)
        _check_revision(issue, data.expected_revision)
        if data.target_status not in TRANSITIONS[IssueStatus(issue.status)]:
            raise AppError("INVALID_TRANSITION", "该状态变更不符合工单流程。", status_code=409)
        if data.target_status == IssueStatus.OPEN and not data.reason:
            raise AppError("REOPEN_REASON_REQUIRED", "重新打开工单必须填写原因。", status_code=422)
        issue.status = data.target_status
        issue.revision += 1
        issue.updated_at = datetime.now(UTC)
        await _revision(session, issue, current, "transition", data.reason)
        result = _detail(issue, current, space)
        finish_action(
            session,
            current.user_id,
            scope,
            key,
            request_hash,
            issue.id,
            result.model_dump(mode="json"),
            200,
        )
        return result


async def list_revisions(
    session: AsyncSession,
    actor: ActorContext,
    issue_id: UUID,
    *,
    limit: int,
    cursor: int | None,
) -> RevisionList:
    async with session.begin():
        await resolve_actor(session, actor.user_id, actor.space_id)
        await _get(session, actor.space_id, issue_id)
        query = (
            select(IssueRevision, User.username)
            .join(User)
            .where(IssueRevision.issue_id == issue_id)
        )
        if cursor is not None:
            query = query.where(IssueRevision.revision < cursor)
        rows = (
            await session.execute(query.order_by(IssueRevision.revision.desc()).limit(limit + 1))
        ).all()
        return RevisionList(
            items=[
                RevisionSummary.model_validate(
                    {
                        "revision": revision.revision,
                        "actor_id": revision.actor_id,
                        "actor_username": username,
                        "action": revision.action,
                        "reason": revision.reason,
                        "snapshot": revision.snapshot,
                        "created_at": revision.created_at,
                    }
                )
                for revision, username in rows[:limit]
            ],
            next_cursor=rows[limit - 1][0].revision if len(rows) > limit else None,
        )


async def list_comments(
    session: AsyncSession,
    actor: ActorContext,
    issue_id: UUID,
    *,
    limit: int,
    cursor: str | None,
) -> CommentList:
    async with session.begin():
        await resolve_actor(session, actor.user_id, actor.space_id)
        await _get(session, actor.space_id, issue_id)
        query = (
            select(IssueComment, User.username).join(User).where(IssueComment.issue_id == issue_id)
        )
        if cursor:
            query = query.where(
                tuple_(IssueComment.created_at, IssueComment.id) > decode_cursor(cursor)
            )
        rows = (
            await session.execute(
                query.order_by(IssueComment.created_at, IssueComment.id).limit(limit + 1)
            )
        ).all()
        return CommentList(
            items=[
                CommentSummary(
                    id=comment.id,
                    issue_id=comment.issue_id,
                    author_id=comment.author_id,
                    author_username=username,
                    body=comment.body,
                    created_at=comment.created_at,
                )
                for comment, username in rows[:limit]
            ],
            next_cursor=encode_cursor(rows[limit - 1][0].created_at, rows[limit - 1][0].id)
            if len(rows) > limit
            else None,
        )


async def add_comment(
    session: AsyncSession,
    actor: ActorContext,
    issue_id: UUID,
    data: CommentCreate,
    key: str,
) -> CommentSummary:
    scope = f"space.{actor.space_id}.issue.{issue_id}.comment.create"
    async with session.begin():
        request_hash, stored = await begin_action(
            session, actor.user_id, scope, key, data.model_dump()
        )
        current, space = await resolve_actor(session, actor.user_id, actor.space_id, lock=True)
        await _get(session, space.id, issue_id, lock=True)
        if current.role == Role.VIEWER:
            _writable(current, space)
        if stored:
            return CommentSummary.model_validate(stored.response_body)
        _writable(current, space)
        user = await session.get(User, current.user_id)
        assert user is not None
        comment = IssueComment(
            id=uuid4(), issue_id=issue_id, author_id=current.user_id, body=data.body
        )
        session.add(comment)
        await session.flush()
        result = CommentSummary(
            id=comment.id,
            issue_id=issue_id,
            author_id=current.user_id,
            author_username=user.username,
            body=comment.body,
            created_at=comment.created_at,
        )
        record(
            session,
            actor_id=current.user_id,
            space_id=space.id,
            action="issue.comment",
            resource_type="issue",
            resource_id=issue_id,
            details={"comment_id": str(comment.id)},
        )
        finish_action(
            session,
            current.user_id,
            scope,
            key,
            request_hash,
            comment.id,
            result.model_dump(mode="json"),
            201,
        )
        return result


async def list_assignees(
    session: AsyncSession,
    actor: ActorContext,
    *,
    limit: int,
    cursor: str | None,
) -> AssigneeList:
    async with session.begin():
        await resolve_actor(session, actor.user_id, actor.space_id)
        query = (
            select(SpaceMember, User.username)
            .join(User)
            .where(
                SpaceMember.space_id == actor.space_id,
                User.is_active.is_(True),
            )
        )
        if cursor:
            query = query.where(
                tuple_(SpaceMember.created_at, SpaceMember.user_id) > decode_cursor(cursor)
            )
        rows = (
            await session.execute(
                query.order_by(SpaceMember.created_at, SpaceMember.user_id).limit(limit + 1)
            )
        ).all()
        return AssigneeList(
            items=[
                AssigneeOption(user_id=member.user_id, username=username)
                for member, username in rows[:limit]
            ],
            next_cursor=encode_cursor(rows[limit - 1][0].created_at, rows[limit - 1][0].user_id)
            if len(rows) > limit
            else None,
        )
