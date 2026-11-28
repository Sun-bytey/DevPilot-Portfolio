from pydantic import ValidationError

from devpilot.agent.context import RunExecutionContext
from devpilot.agent.evidence import save_evidence
from devpilot.agent.tools.schemas import GetIssue, ProposeIssue, SearchIssues, ToolError, ToolResult
from devpilot.auth.dependencies import resolve_actor
from devpilot.errors import AppError
from devpilot.issues import service
from devpilot.issues.models import Priority
from devpilot.issues.schemas import IssueCreate
from devpilot.retrieval.tokenization import tokenize
from devpilot.runs.schemas import IssueDraft
from devpilot.runs.service import available_evidence
from devpilot.spaces.models import Role


async def search_issues(context: RunExecutionContext, args: SearchIssues) -> ToolResult:
    actor = await context.authorize()
    async with context.factory() as session:
        result = await service.list_issues(
            session,
            actor,
            query=args.query,
            status=args.status,
            priority=None,
            assignee_id=None,
            limit=args.limit,
            cursor=None,
        )
        was_truncated = result.next_cursor is not None
        if not result.items:
            terms = list(dict.fromkeys(word for word in tokenize(args.query) if len(word) > 1))[:3]
            matched = {}
            truncated = False
            for term in terms:
                found = await service.list_issues(
                    session,
                    actor,
                    query=term,
                    status=args.status,
                    priority=None,
                    assignee_id=None,
                    limit=args.limit,
                    cursor=None,
                )
                matched.update({item.id: item for item in found.items})
                truncated = truncated or found.next_cursor is not None
            result.items = list(matched.values())[: args.limit]
            was_truncated = truncated or len(matched) > args.limit
    entries = [
        {
            "issue_id": str(item.id),
            "issue_no": item.issue_no,
            "title": item.title,
            "revision": item.revision,
            "status": item.status,
        }
        for item in result.items
    ]
    await context.authorize()
    return ToolResult(ok=True, data={"issues": entries}, truncated=was_truncated)


async def get_issue(context: RunExecutionContext, args: GetIssue) -> ToolResult:
    actor = await context.authorize()
    try:
        async with context.factory() as session:
            detail = await service.get_issue(session, actor, args.issue_id)
    except AppError as error:
        if context.configuration.get("agent_mode") != "multi" or (
            error.code != "RESOURCE_NOT_FOUND" or error.status_code != 404
        ):
            raise
        await context.authorize()
        return ToolResult(
            ok=False,
            error=ToolError(
                code="ISSUE_NOT_AVAILABLE",
                message="当前空间无法读取该工单。请使用已核对的工单 ID 或现有证据。",
            ),
        )
    snapshot = detail.model_dump(mode="json")
    evidence = await save_evidence(context, issue_id=detail.id, snapshot=snapshot)
    await context.authorize()
    return ToolResult(
        ok=True,
        data={
            "evidence_id": evidence.label,
            "issue_id": str(detail.id),
            "revision": detail.revision,
            "observed_at": detail.observed_at.isoformat(),
            "snapshot": evidence.excerpt[:6000],
        },
        evidence_ids=[evidence.label],
        truncated=len(evidence.excerpt) > 6000,
    )


async def propose_issue(context: RunExecutionContext, args: ProposeIssue) -> ToolResult:
    actor = await context.authorize()
    if actor.role == Role.VIEWER:
        raise AppError("PERMISSION_DENIED", "只读成员不能生成工单候选。", status_code=403)
    async with context.factory() as session, session.begin():
        from devpilot.runs.models import Run

        run = await session.get(Run, context.run_id)
        assert run is not None
        _, space = await resolve_actor(session, actor.user_id, actor.space_id)
        if space.archived_at:
            raise AppError("SPACE_ARCHIVED", "归档空间不允许拟定工单。")
        evidence, sources = await available_evidence(session, actor, run)
        labels = {item.label for item in evidence if item.id in sources}
    if not set(args.evidence_ids) <= labels:
        raise AppError("INVALID_CITATION", "工单候选引用不属于本次可见证据。")
    try:
        checked = IssueCreate(
            title=args.title,
            description=args.description,
            reproduction_steps=args.steps,
            acceptance_criteria=args.criteria,
            priority=Priority(args.priority),
        )
    except ValidationError:
        raise AppError("INVALID_DRAFT", "草稿不符合现有工单的字段规则。") from None
    candidate = IssueDraft(
        title=checked.title,
        description=checked.description,
        steps=checked.reproduction_steps,
        criteria=checked.acceptance_criteria,
        priority=args.priority,
        evidence_ids=args.evidence_ids,
    )
    return ToolResult(
        ok=True,
        data={"candidate": candidate.model_dump(mode="json")},
        evidence_ids=args.evidence_ids,
    )
