import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4, uuid5

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from devpilot.audit.service import record
from devpilot.auth.dependencies import ActorContext, resolve_actor
from devpilot.errors import AppError
from devpilot.idempotency import begin_action, finish_action
from devpilot.issues.models import Priority
from devpilot.issues.schemas import IssueCreate
from devpilot.jobs.models import Job, JobOutbox
from devpilot.llm.ledger import Factory
from devpilot.runs.events import append_event
from devpilot.runs.locking import RunRows, locked_run
from devpilot.runs.models import ApprovalRequest, Message, Run
from devpilot.runs.schemas import (
    AnalysisResult,
    ApprovalDecision,
    ApprovalEdit,
    ApprovalSummary,
    IssueDraft,
    RunSummary,
)
from devpilot.runs.service import available_evidence, get_owned, present
from devpilot.spaces.models import Role


def normalize(data: IssueDraft) -> dict[str, Any]:
    try:
        checked = IssueCreate(
            title=data.title,
            description=data.description,
            reproduction_steps=data.steps,
            acceptance_criteria=data.criteria,
            priority=Priority(data.priority),
        )
    except ValidationError:
        raise AppError("INVALID_DRAFT", "草稿字段不符合工单规则。", status_code=422) from None
    return IssueDraft(
        title=checked.title,
        description=checked.description,
        steps=checked.reproduction_steps,
        criteria=checked.acceptance_criteria,
        priority=checked.priority.value,
        evidence_ids=list(dict.fromkeys(data.evidence_ids)),
    ).model_dump(mode="json")


def payload_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


async def current_approval(session: AsyncSession, rid: UUID) -> ApprovalRequest | None:
    value: ApprovalRequest | None = await session.scalar(
        select(ApprovalRequest)
        .where(ApprovalRequest.run_id == rid)
        .order_by(ApprovalRequest.draft_revision.desc())
        .limit(1)
    )
    return value


async def validate_sources(
    session: AsyncSession,
    actor: ActorContext,
    run: Run,
    payload: dict[str, Any],
) -> None:
    evidence, sources = await available_evidence(session, actor, run)
    labels = {item.label for item in evidence if item.id in sources}
    if any(item.id not in sources for item in evidence):
        raise AppError("SOURCE_UNAVAILABLE", "来源已不可访问，请重新运行。", status_code=409)
    if not set(payload["evidence_ids"]) <= labels:
        raise AppError("INVALID_CITATION", "草稿引用必须来自本次可见证据。", status_code=422)


def end_without_issue(rows: RunRows, approval: ApprovalRequest, status: str, code: str) -> None:
    approval.status = status
    approval.decision_at = datetime.now(UTC)
    rows.run.status = rows.job.status = (
        "cancelled" if status in {"rejected", "expired"} or code == "RUN_CANCELLED" else "failed"
    )
    rows.run.error = rows.job.last_error = code
    rows.run.finished_at = rows.job.heartbeat_at = datetime.now(UTC)
    rows.job.dispatch_generation += 1
    rows.run.result = AnalysisResult(
        status="insufficient_evidence",
        summary="本次工单草稿已结束，未创建工单。",
        missing_information=[code],
    ).model_dump(mode="json")
    rows.session.add(
        Message(
            conversation_id=rows.run.conversation_id,
            run_id=rows.run.id,
            role="assistant",
            content="本次工单草稿已结束，未创建工单。",
        )
    )
    append_event(
        rows.session,
        rows.run,
        "approval.updated",
        {"approval_id": str(approval.id), "status": status},
    )
    append_event(rows.session, rows.run, rows.run.status, {"code": code})


async def context_error(rows: RunRows, approval: ApprovalRequest) -> AppError | None:
    try:
        actor, space = await resolve_actor(
            rows.session, rows.run.owner_id, rows.run.space_id, lock=True
        )
    except AppError as error:
        end_without_issue(rows, approval, "superseded", error.code)
        return error
    code = None
    if actor.role == Role.VIEWER:
        code = "PERMISSION_DENIED"
    elif space.archived_at:
        code = "SPACE_ARCHIVED"
    elif space.corpus_revision != approval.corpus_revision:
        code = "CONTEXT_CHANGED"
    elif approval.expires_at <= datetime.now(UTC):
        end_without_issue(rows, approval, "expired", "APPROVAL_EXPIRED")
        return AppError("APPROVAL_EXPIRED", "审批已过期，未创建工单。", status_code=409)
    else:
        try:
            from devpilot.memory.summarization import validate_context

            await validate_context(rows)
            await validate_sources(rows.session, actor, rows.run, approval.payload)
        except AppError as error:
            code = error.code
    if code:
        end_without_issue(rows, approval, "superseded", code)
        return AppError(code, "审批上下文已变化，未创建工单，请重新运行。", status_code=409)
    return None


async def prepare(context: Any, answer: AnalysisResult) -> str:
    await context.authorize()
    group = uuid5(context.run_id, "issue-approval")
    async with locked_run(context.factory, context.job_id) as rows:
        if rows is None or not rows.active(context.dispatch, context.execution):
            raise AppError("EXECUTION_SUPERSEDED", "任务执行权已变化。")
        actor, space = await resolve_actor(rows.session, rows.run.owner_id, rows.run.space_id)
        if actor.role == Role.VIEWER or space.archived_at:
            raise AppError("PERMISSION_DENIED", "当前不能拟定工单。", status_code=403)
        assert answer.issue_draft is not None
        payload = normalize(answer.issue_draft)
        await validate_sources(rows.session, actor, rows.run, payload)
        if space.corpus_revision != rows.run.corpus_manifest["corpus_revision"]:
            raise AppError("CONTEXT_CHANGED", "资料库已更新，请重新运行。", status_code=409)
        existing = await current_approval(rows.session, rows.run.id)
        if existing is None:
            rows.session.add(
                ApprovalRequest(
                    id=uuid4(),
                    run_id=rows.run.id,
                    approval_group_id=group,
                    draft_revision=1,
                    corpus_revision=space.corpus_revision,
                    payload=payload,
                    payload_hash=payload_hash(payload),
                    status="preparing",
                    expires_at=datetime.now(UTC) + timedelta(hours=24),
                )
            )
            rows.run.result = answer.model_dump(mode="json")
    return str(group)


async def publish_pending(context: Any, group: str) -> None:
    # The caller verifies the durable graph interrupt before publishing business state.
    async with locked_run(context.factory, context.job_id) as rows:
        if rows is None or not rows.active(context.dispatch, context.execution):
            raise AppError("EXECUTION_SUPERSEDED", "任务执行权已变化。")
        approval = await current_approval(rows.session, rows.run.id)
        if (
            approval is None
            or str(approval.approval_group_id) != group
            or approval.status != "preparing"
        ):
            raise AppError("APPROVAL_STATE_INVALID", "审批等待点与草稿不一致。")
        if await context_error(rows, approval):
            return
        make_pending(rows, approval)


def make_pending(rows: RunRows, approval: ApprovalRequest) -> None:
    approval.status = "pending"
    rows.run.status, rows.job.status = "waiting_approval", "waiting"
    rows.run.error, rows.run.finished_at, rows.run.recoverable = None, None, False
    rows.job.heartbeat_at = datetime.now(UTC)
    append_event(
        rows.session,
        rows.run,
        "approval.required",
        {
            "approval_id": str(approval.id),
            "draft_revision": approval.draft_revision,
        },
        event_key="approval.required:" + str(approval.approval_group_id),
    )


async def cancel_rows(rows: RunRows) -> None:
    approval = await current_approval(rows.session, rows.run.id)
    if approval and approval.status in {"pending", "approved", "preparing"}:
        end_without_issue(rows, approval, "superseded", "RUN_CANCELLED")
    else:
        rows.run.status = rows.job.status = "cancelled"
        rows.job.dispatch_generation += 1
        rows.run.error = "RUN_CANCELLED"
        rows.run.finished_at = datetime.now(UTC)
        append_event(rows.session, rows.run, "cancelled", {"code": "RUN_CANCELLED"})
    rows.run.recoverable = False


async def lock_request(session: AsyncSession, user: UUID, aid: UUID) -> RunRows:
    initial = await session.get(ApprovalRequest, aid)
    if initial is None:
        raise AppError("RESOURCE_NOT_FOUND", "审批不存在或不可访问。", status_code=404)
    initial_run, _ = await get_owned(session, user, initial.run_id)
    actor, space = await resolve_actor(session, user, initial_run.space_id, lock=True)
    run = await session.scalar(
        select(Run)
        .where(Run.id == initial_run.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    assert run is not None
    job = await session.scalar(
        select(Job)
        .where(Job.kind == "rag_run", Job.resource_id == run.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    await session.refresh(initial, with_for_update=True)
    if actor.role == Role.VIEWER:
        raise AppError("PERMISSION_DENIED", "只读成员不能审批。", status_code=403)
    if space.archived_at:
        raise AppError("SPACE_ARCHIVED", "空间已归档。", status_code=409)
    assert job is not None
    return RunRows(session, run, job)


def check_version(approval: ApprovalRequest, revision: int, digest: str | None = None) -> None:
    if (
        approval.draft_revision != revision
        or digest is not None
        and digest != approval.payload_hash
    ):
        raise AppError(
            "APPROVAL_CONFLICT", "草稿版本或内容已变化，请重新加载后审阅。", status_code=409
        )


async def edit(session: AsyncSession, user: UUID, aid: UUID, data: ApprovalEdit) -> ApprovalSummary:
    error = None
    result = None
    async with session.begin():
        rows = await lock_request(session, user, aid)
        approval = await session.get(ApprovalRequest, aid)
        assert approval is not None
        check_version(approval, data.expected_revision)
        if approval.status != "pending" or rows.run.status != "waiting_approval":
            raise AppError("APPROVAL_CONFLICT", "草稿已处理，请重新加载。", status_code=409)
        error = await context_error(rows, approval)
        if error is None:
            payload = normalize(data.payload)
            actor, _ = await resolve_actor(session, user, rows.run.space_id)
            await validate_sources(session, actor, rows.run, payload)
            approval.status = "superseded"
            await session.flush()
            updated = ApprovalRequest(
                id=uuid4(),
                run_id=rows.run.id,
                approval_group_id=approval.approval_group_id,
                draft_revision=approval.draft_revision + 1,
                corpus_revision=approval.corpus_revision,
                payload=payload,
                payload_hash=payload_hash(payload),
                status="pending",
                expires_at=approval.expires_at,
            )
            session.add(updated)
            if rows.run.result:
                rows.run.result = {**rows.run.result, "issue_draft": payload}
            append_event(
                session,
                rows.run,
                "approval.updated",
                {"approval_id": str(updated.id), "draft_revision": updated.draft_revision},
            )
            record(
                session,
                actor_id=user,
                space_id=rows.run.space_id,
                action="approval.edit",
                resource_type="approval",
                resource_id=updated.id,
            )
            await session.flush()
            result = ApprovalSummary.model_validate(updated).model_copy(update={"can_decide": True})
    if error:
        raise error
    assert result is not None
    return result


async def decide(
    session: AsyncSession, user: UUID, aid: UUID, data: ApprovalDecision, key: str
) -> RunSummary:
    error = None
    async with session.begin():
        rows = await lock_request(session, user, aid)
        approval = await session.get(ApprovalRequest, aid)
        assert approval is not None
        check_version(approval, data.expected_revision, data.payload_hash)
        scope = f"approval.{aid}.decide"
        digest, stored = await begin_action(session, user, scope, key, data.model_dump(mode="json"))
        actor, _ = await resolve_actor(session, user, rows.run.space_id)
        same_decision = (
            data.decision == "approve"
            and approval.status in {"approved", "executed"}
            or data.decision == "reject"
            and approval.status == "rejected"
        )
        if stored or same_decision:
            return await present(session, actor, rows.run)
        if approval.status != "pending" or rows.run.status != "waiting_approval":
            raise AppError(
                "APPROVAL_CONFLICT", "审批已处理或草稿已更新，请重新加载。", status_code=409
            )
        error = await context_error(rows, approval)
        if error is None:
            approval.approved_by = user
            approval.decision_at = datetime.now(UTC)
            if data.decision == "reject":
                end_without_issue(rows, approval, "rejected", "APPROVAL_REJECTED")
            else:
                approval.status = "approved"
                rows.run.status = "queued"
                rows.job.status = "pending"
                rows.job.dispatch_generation += 1
                rows.job.next_attempt_at = datetime.now(UTC)
                session.add(JobOutbox(job_id=rows.job.id, generation=rows.job.dispatch_generation))
                append_event(
                    session,
                    rows.run,
                    "approval.updated",
                    {"approval_id": str(aid), "status": "approved"},
                )
                append_event(session, rows.run, "queued", {"reason": "approval"})
            record(
                session,
                actor_id=user,
                space_id=rows.run.space_id,
                action="approval." + data.decision,
                resource_type="approval",
                resource_id=aid,
            )
            await session.flush()
            response = await present(session, actor, rows.run)
            finish_action(
                session, user, scope, key, digest, aid, response.model_dump(mode="json"), 200
            )
    if error:
        raise error
    return response


async def expire_waiting(factory: Factory, rid: UUID | None = None) -> None:
    async with factory() as session:
        query = (
            select(Job.id)
            .join(Run, Run.id == Job.resource_id)
            .join(ApprovalRequest, ApprovalRequest.run_id == Run.id)
            .where(
                Job.kind == "rag_run",
                Run.status == "waiting_approval",
                ApprovalRequest.status == "pending",
                ApprovalRequest.expires_at <= datetime.now(UTC),
            )
        )
        if rid:
            query = query.where(Run.id == rid)
        ids = list(await session.scalars(query.limit(100)))
    for jid in ids:
        async with locked_run(factory, jid) as rows:
            if rows is None or rows.run.status != "waiting_approval":
                continue
            approval = await current_approval(rows.session, rows.run.id)
            if (
                approval
                and approval.status == "pending"
                and approval.expires_at <= datetime.now(UTC)
            ):
                end_without_issue(rows, approval, "expired", "APPROVAL_EXPIRED")


async def cancel(session: AsyncSession, user: UUID, rid: UUID) -> RunSummary:
    async with session.begin():
        initial_run, _ = await get_owned(session, user, rid)
        actor, _ = await resolve_actor(session, user, initial_run.space_id, lock=True)
        run = await session.scalar(
            select(Run)
            .where(Run.id == rid)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        assert run is not None
        job = await session.scalar(
            select(Job)
            .where(Job.kind == "rag_run", Job.resource_id == rid)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        assert job is not None
        if run.status in {"succeeded", "failed", "cancelled", "cancelling"}:
            return await present(session, actor, run)
        if run.status == "running":
            run.status = "cancelling"
            job.dispatch_generation += 1
            append_event(session, run, "cancel_requested", {})
        else:
            await cancel_rows(RunRows(session, run, job))
        record(
            session,
            actor_id=user,
            space_id=run.space_id,
            action="run.cancel",
            resource_type="run",
            resource_id=rid,
        )
        await session.flush()
        return await present(session, actor, run)
