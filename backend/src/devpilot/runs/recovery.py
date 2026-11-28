from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from devpilot.audit.service import record
from devpilot.auth.dependencies import resolve_actor
from devpilot.config import Settings
from devpilot.db import create_engine, create_session_factory
from devpilot.errors import AppError
from devpilot.idempotency import begin_action, finish_action
from devpilot.jobs.models import Job
from devpilot.jobs.service import lock_key, redispatch
from devpilot.llm.models import ModelCall
from devpilot.runs.events import append_event
from devpilot.runs.locking import RunRows, locked_run
from devpilot.runs.models import NONTERMINAL, Run
from devpilot.runs.process_lock import ProcessLock
from devpilot.runs.schemas import RunSummary
from devpilot.runs.service import get_owned, present


def compatible(run: Run, settings: Settings) -> bool:
    from devpilot.runs.runner import pipeline_snapshot

    return all(
        run.config_snapshot.get(key) == value
        for key, value in pipeline_snapshot(
            settings, run.config_snapshot.get("agent_mode", "rag")
        ).items()
    )


def fail(rows: RunRows, code: str, *, recoverable: bool = False) -> None:
    rows.run.status = rows.job.status = "failed"
    rows.run.error = rows.job.last_error = code
    rows.run.recoverable = recoverable
    rows.run.finished_at = rows.job.heartbeat_at = datetime.now(UTC)
    append_event(rows.session, rows.run, "failed", {"code": code})


async def enqueue(rows: RunRows, settings: Settings) -> None:
    if not compatible(rows.run, settings):
        raise AppError(
            "PIPELINE_VERSION_MISMATCH", "图或配置版本不兼容，请新建任务。", status_code=409
        )
    if rows.job.recoveries >= min(3, settings.job_max_recoveries):
        raise AppError("RECOVERY_LIMIT", "本任务已达到三次恢复上限，请新建任务。", status_code=409)
    if rows.run.active_seconds >= settings.agent_timeout_seconds:
        raise AppError("TIME_BUDGET_EXCEEDED", "本任务累计活跃时间已耗尽。", status_code=409)
    if await rows.session.scalar(
        select(Run.id).where(
            Run.conversation_id == rows.run.conversation_id,
            Run.id != rows.run.id,
            Run.status.in_(NONTERMINAL),
        )
    ):
        raise AppError("CONVERSATION_BUSY", "同一会话已有其他未结束任务。", status_code=409)
    actor, space = await resolve_actor(rows.session, rows.run.owner_id, rows.run.space_id)
    if space.archived_at:
        raise AppError("SPACE_ARCHIVED", "空间已归档，不能恢复任务。", status_code=409)
    from devpilot.runs.approvals import current_approval, validate_sources
    from devpilot.runs.service import available_evidence

    evidence, sources = await available_evidence(rows.session, actor, rows.run)
    if any(item.id not in sources for item in evidence):
        raise AppError("SOURCE_UNAVAILABLE", "来源已不可访问，不能恢复任务。", status_code=409)
    approval = await current_approval(rows.session, rows.run.id)
    if approval:
        if approval.status not in {"preparing", "pending", "approved"}:
            raise AppError("APPROVAL_STATE_INVALID", "审批已结束，不能恢复。", status_code=409)
        from devpilot.runs.approvals import context_error

        error = await context_error(rows, approval)
        if error:
            return
        await validate_sources(rows.session, actor, rows.run, approval.payload)
    previous = rows.job.execution_generation
    redispatch(rows.session, rows.job, recovery=True)
    rows.run.status, rows.run.error, rows.run.finished_at = "queued", None, None
    rows.run.recoverable = False
    append_event(
        rows.session,
        rows.run,
        "queued",
        {
            "reason": "recovery",
            "recovery_count": rows.job.recoveries,
            "previous_execution": previous,
            "dispatch_generation": rows.job.dispatch_generation,
        },
    )


async def retry(
    session: AsyncSession, user: UUID, rid: UUID, key: str, settings: Settings
) -> RunSummary:
    async with session.begin():
        initial, _ = await get_owned(session, user, rid)
        actor, _ = await resolve_actor(session, user, initial.space_id, lock=True)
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
        scope = f"run.{rid}.retry"
        digest, stored = await begin_action(session, user, scope, key, {"run_id": str(rid)})
        if stored or run.status in {"queued", "running", "waiting_approval", "succeeded"}:
            return await present(session, actor, run)
        if run.status != "failed" or not run.recoverable:
            raise AppError(
                "RUN_NOT_RECOVERABLE",
                "本任务不能自动继续，请按故障说明处理或新建任务。",
                status_code=409,
            )
        await enqueue(RunRows(session, run, job), settings)
        record(
            session,
            actor_id=user,
            space_id=run.space_id,
            action="run.retry",
            resource_type="run",
            resource_id=rid,
        )
        await session.flush()
        response = await present(session, actor, run)
        finish_action(session, user, scope, key, digest, rid, response.model_dump(mode="json"), 200)
        return response


async def recover_runs(
    settings: Settings, *, now: datetime | None = None, operator_run: UUID | None = None
) -> int:
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(seconds=settings.job_stale_seconds)
    engine = create_engine(settings)
    factory = create_session_factory(engine)
    count = 0
    try:
        async with factory() as session:
            query = select(Job.id).join(Run, Run.id == Job.resource_id).where(Job.kind == "rag_run")
            if operator_run:
                query = query.where(Run.id == operator_run)
            else:
                query = query.where(
                    ((Job.status == "running") & (Job.heartbeat_at < cutoff))
                    | ((Job.status == "dispatched") & (Job.dispatched_at < cutoff))
                    | ((Run.status == "failed") & Run.recoverable.is_(True))
                )
            ids = list(await session.scalars(query.limit(100)))
        for jid in ids:
            async with factory() as session:
                initial = await session.get(Job, jid)
                assert initial is not None
                rid = initial.resource_id
            async with engine.connect() as lease:
                acquired = await lease.scalar(
                    text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key(rid)}
                )
                await lease.commit()
                if not acquired:
                    continue
                process = ProcessLock(settings, rid)
                try:
                    stopped = process.acquire()
                    async with locked_run(factory, jid) as rows:
                        if rows is None or rows.run.status in {"succeeded", "cancelled"}:
                            continue
                        if (
                            operator_run
                            and rows.run.status == "failed"
                            and not (
                                rows.run.recoverable
                                or rows.run.error == "RECOVERY_REQUIRES_OPERATOR"
                            )
                        ):
                            raise AppError(
                                "RUN_NOT_RECOVERABLE",
                                "此错误不能恢复，请新建任务。",
                                status_code=409,
                            )
                        seen = (
                            rows.job.heartbeat_at
                            if rows.job.status == "running"
                            else rows.job.dispatched_at
                        )
                        failed = rows.run.status == "failed" and rows.run.recoverable
                        if not operator_run and not failed and (seen is None or seen >= cutoff):
                            continue
                        if not stopped:
                            fail(rows, "RECOVERY_REQUIRES_OPERATOR")
                            continue
                        if not compatible(rows.run, settings):
                            fail(rows, "PIPELINE_VERSION_MISMATCH")
                            continue
                        observed_generation, observed_status = (
                            rows.job.dispatch_generation,
                            rows.job.status,
                        )
                    # Read checkpoint outside the transaction, holding both execution locks.
                    snapshot = None
                    if rows.run.config_snapshot.get("agent_mode") in {"single", "multi"}:
                        from devpilot.agent.graph import graph_snapshot

                        snapshot = await graph_snapshot(settings, rid)
                    async with locked_run(factory, jid) as rows:
                        if rows is None or rows.run.status in {"succeeded", "cancelled"}:
                            continue
                        if (
                            rows.job.dispatch_generation != observed_generation
                            or rows.job.status != observed_status
                        ):
                            continue
                        if rows.run.status == "cancelling":
                            from devpilot.runs.approvals import cancel_rows

                            await cancel_rows(rows)
                            continue
                        from devpilot.runs.approvals import (
                            context_error,
                            current_approval,
                            make_pending,
                        )

                        approval = await current_approval(rows.session, rid)
                        if approval and snapshot is None:
                            fail(rows, "CHECKPOINT_MISSING")
                            continue
                        if rows.job.status == "running":
                            # Reserve one heartbeat interval for the unobserved crash tail.
                            rows.run.active_seconds += settings.job_heartbeat_seconds
                        if (
                            snapshot
                            and snapshot.next == ("wait_approval",)
                            and any(task.interrupts for task in snapshot.tasks)
                            and approval
                            and snapshot.values.get("approval_group_id")
                            == str(approval.approval_group_id)
                            and approval.status in {"preparing", "pending"}
                        ):
                            if await context_error(rows, approval):
                                continue
                            if approval.status == "preparing":
                                make_pending(rows, approval)
                            continue
                        if rows.run.status == "waiting_approval":
                            continue
                        await rows.session.execute(
                            update(ModelCall)
                            .where(ModelCall.job_id == jid, ModelCall.status == "running")
                            .values(status="failed", error_code="WORKER_INTERRUPTED")
                        )
                        try:
                            await enqueue(rows, settings)
                        except AppError as error:
                            fail(rows, error.code)
                        else:
                            count += int(rows.run.status == "queued")
                finally:
                    process.close()
                    await lease.execute(
                        text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key(rid)}
                    )
                    await lease.commit()
        return count
    finally:
        await engine.dispose()
