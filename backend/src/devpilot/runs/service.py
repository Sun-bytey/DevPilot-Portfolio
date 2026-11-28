import hashlib
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from devpilot.audit.service import record
from devpilot.auth.dependencies import ActorContext, resolve_actor
from devpilot.config import Settings
from devpilot.conversations.service import owned
from devpilot.errors import AppError
from devpilot.idempotency import begin_action, finish_action
from devpilot.issues.models import Issue, IssueRevision
from devpilot.jobs.models import Job, JobOutbox
from devpilot.pagination import decode_cursor, encode_cursor
from devpilot.retrieval.service import build_manifest, hit, visible_chunks
from devpilot.runs.events import append_event
from devpilot.runs.models import NONTERMINAL, Evidence, Message, Run, RunEvent, ToolObservation
from devpilot.runs.schemas import EvidenceDetail, RunCreate, RunList, RunSummary


async def get_owned(session: AsyncSession, user_id: UUID, rid: UUID) -> tuple[Run, ActorContext]:
    run = await session.get(Run, rid)
    if run is None or run.owner_id != user_id:
        raise AppError("RESOURCE_NOT_FOUND", "运行不存在或不可访问。", status_code=404)
    actor, _ = await resolve_actor(session, user_id, run.space_id)
    return run, actor


async def available_evidence(
    session: AsyncSession,
    actor: ActorContext,
    run: Run,
) -> tuple[list[Evidence], dict[UUID, dict[str, Any]]]:
    evidence = list(
        await session.scalars(
            select(Evidence).where(Evidence.run_id == run.id).order_by(Evidence.label)
        )
    )
    if not evidence:
        return [], {}
    visible = {
        chunk.id: (chunk, document, version)
        for chunk, document, version in await visible_chunks(
            session,
            actor,
            run.corpus_manifest,
            [item.source_id for item in evidence if item.source_id],
        )
    }
    sources = {}
    for item in evidence:
        if item.kind == "issue":
            from devpilot.agent.evidence import issue_excerpt

            issue = await session.get(Issue, item.issue_id)
            revision = await session.get(IssueRevision, (item.issue_id, item.source_revision))
            if issue is None or issue.space_id != actor.space_id or revision is None:
                continue
            excerpt = issue_excerpt(revision.snapshot)
            if (
                item.excerpt != excerpt
                or item.content_hash != hashlib.sha256(excerpt.encode()).hexdigest()
            ):
                continue
            if item.locator != {"kind": "issue", "revision": item.source_revision}:
                continue
            sources[item.id] = {
                "kind": "issue",
                "issue_id": str(issue.id),
                "issue_no": issue.issue_no,
                "title": revision.snapshot["title"],
                "revision": item.source_revision,
                "current_revision": issue.revision,
                "source_stale": issue.revision != item.source_revision,
                "observed_at": item.observed_at.isoformat(),
                "excerpt": excerpt,
                "locator": item.locator,
                "content_hash": item.content_hash,
            }
            continue
        source = visible.get(item.source_id) if item.source_id else None
        if source is None:
            continue
        chunk, document, version = source
        if (
            item.version_id != version.id
            or item.source_revision != version.version_no
            or item.locator != chunk.locator
            or item.excerpt != chunk.text
            or item.content_hash != chunk.text_hash
        ):
            continue
        sources[item.id] = hit(chunk, document, version, 0).model_dump(mode="json")
    return evidence, sources


async def present(session: AsyncSession, actor: ActorContext, run: Run) -> RunSummary:
    evidence, sources = await available_evidence(session, actor, run)
    unavailable = any(item.id not in sources for item in evidence)
    _, space = await resolve_actor(session, actor.user_id, actor.space_id)
    result = RunSummary.model_validate(run)
    from devpilot.memory.summarization import validate_context
    from devpilot.runs.locking import RunRows

    job = await session.scalar(select(Job).where(Job.kind == "rag_run", Job.resource_id == run.id))
    if job:
        try:
            await validate_context(RunRows(session, run, job))
        except AppError:
            result.context_changed = True
    result.recovery_count = job.recoveries if job else 0
    result.can_retry = (
        run.status == "failed"
        and run.recoverable
        and result.recovery_count < 3
        and not unavailable
        and space.archived_at is None
        and not result.context_changed
    )
    result.history_truncated = run.events_min_seq > 1
    result.source_unavailable = unavailable
    if unavailable:
        result.result = None
    result.corpus_changed = space.corpus_revision != run.corpus_manifest["corpus_revision"]
    result.events = [
        {
            "seq": event.seq,
            "type": event.type,
            "payload": event.payload,
            "created_at": event.created_at.isoformat(),
        }
        for event in await session.scalars(
            select(RunEvent).where(RunEvent.run_id == run.id).order_by(RunEvent.seq)
        )
    ]
    result.evidence = [
        {"id": str(item.id), "label": item.label, "source_unavailable": item.id not in sources}
        for item in evidence
    ]
    if not unavailable:
        from datetime import UTC, datetime

        from devpilot.runs.approvals import current_approval
        from devpilot.runs.schemas import ApprovalSummary
        from devpilot.spaces.models import Role

        approval = await current_approval(session, run.id)
        if approval:
            result.approval = ApprovalSummary.model_validate(approval)
            result.approval.can_decide = (
                approval.status == "pending"
                and run.status == "waiting_approval"
                and approval.expires_at > datetime.now(UTC)
                and not space.archived_at
                and actor.role != Role.VIEWER
                and not result.corpus_changed
                and not result.context_changed
            )
        result.tool_observations = [
            {
                "call_id": item.call_id,
                "name": item.name,
                "arguments": item.arguments,
                "result": item.result,
                "created_at": item.created_at.isoformat(),
            }
            for item in await session.scalars(
                select(ToolObservation)
                .where(ToolObservation.run_id == run.id)
                .order_by(ToolObservation.created_at, ToolObservation.id)
            )
        ]
    return result


async def create_run(
    session: AsyncSession, user_id: UUID, cid: UUID, data: RunCreate, key: str, settings: Settings
) -> RunSummary:
    async with session.begin():
        scope = f"conversation.{cid}.run.create"
        request_hash, stored = await begin_action(
            session, user_id, scope, key, data.model_dump(mode="json")
        )
        conversation, actor = await owned(session, user_id, cid, lock=True)
        if stored:
            run, _ = await get_owned(session, user_id, UUID(stored.response_body["id"]))
            return await present(session, actor, run)
        _, space = await resolve_actor(session, user_id, conversation.space_id)
        if space.archived_at:
            raise AppError("SPACE_ARCHIVED", "归档空间不允许发起问答。", status_code=409)
        if await session.scalar(
            select(Run.id).where(Run.conversation_id == cid, Run.status.in_(NONTERMINAL))
        ):
            raise AppError(
                "CONVERSATION_BUSY", "此会话仍有未结束任务，请等待完成。", status_code=409
            )
        from devpilot.runs.runner import pipeline_snapshot

        rid, jid = uuid4(), uuid4()
        manifest = await build_manifest(session, actor, data.product_version)
        snapshot = {
            **data.config.model_dump(),
            **pipeline_snapshot(settings, data.agent_mode),
            "product_version": manifest["product_version"],
            "agent_mode": data.agent_mode,
        }
        run = Run(
            id=rid,
            graph_thread_id=rid,
            space_id=space.id,
            owner_id=user_id,
            conversation_id=cid,
            input=data.query,
            input_hash=hashlib.sha256(data.query.encode()).hexdigest(),
            config_snapshot=snapshot,
            corpus_manifest=manifest,
        )
        session.add(run)
        await session.flush()
        session.add(Message(conversation_id=cid, run_id=rid, role="user", content=data.query))
        job = Job(id=jid, space_id=space.id, kind="rag_run", resource_id=rid)
        session.add(job)
        await session.flush()
        session.add(JobOutbox(job_id=jid, generation=1))
        append_event(session, run, "queued", {"job_id": str(jid)})
        record(
            session,
            actor_id=user_id,
            space_id=space.id,
            action="run.create",
            resource_type="run",
            resource_id=rid,
        )
        await session.flush()
        response = await present(session, actor, run)
        finish_action(
            session, user_id, scope, key, request_hash, rid, response.model_dump(mode="json"), 202
        )
        return response


async def get_run(session: AsyncSession, user_id: UUID, rid: UUID) -> RunSummary:
    async with session.begin():
        run, actor = await get_owned(session, user_id, rid)
        actor, _ = await resolve_actor(session, user_id, run.space_id, lock=True)
        locked = await session.scalar(
            select(Run)
            .where(Run.id == rid)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        assert locked is not None
        return await present(session, actor, locked)


async def list_runs(
    session: AsyncSession,
    user_id: UUID,
    sid: UUID,
    limit: int,
    cursor: str | None,
    cid: UUID | None = None,
) -> RunList:
    async with session.begin():
        actor, _ = await resolve_actor(session, user_id, sid)
        if cid:
            conversation, _ = await owned(session, user_id, cid)
            if conversation.space_id != sid:
                raise AppError("RESOURCE_NOT_FOUND", "会话不存在。", status_code=404)
        statement = select(Run).where(Run.owner_id == user_id, Run.space_id == sid)
        if cid:
            statement = statement.where(Run.conversation_id == cid)
        if cursor:
            statement = statement.where(tuple_(Run.created_at, Run.id) < decode_cursor(cursor))
        runs = list(
            await session.scalars(
                statement.order_by(Run.created_at.desc(), Run.id.desc()).limit(limit + 1)
            )
        )
        return RunList(
            items=[await present(session, actor, run) for run in runs[:limit]],
            next_cursor=encode_cursor(runs[limit - 1].created_at, runs[limit - 1].id)
            if len(runs) > limit
            else None,
        )


async def get_evidence(
    session: AsyncSession, user_id: UUID, rid: UUID, eid: UUID
) -> EvidenceDetail:
    async with session.begin():
        run, actor = await get_owned(session, user_id, rid)
        evidence, sources = await available_evidence(session, actor, run)
        item = next((item for item in evidence if item.id == eid), None)
        if item is None:
            raise AppError("RESOURCE_NOT_FOUND", "引用不存在或不属于此运行。", status_code=404)
        return EvidenceDetail(
            id=item.id,
            label=item.label,
            source_unavailable=item.id not in sources,
            source=sources.get(item.id),
        )
