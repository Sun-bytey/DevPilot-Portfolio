from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text, update

from devpilot.config import Settings
from devpilot.db import create_engine, create_session_factory
from devpilot.jobs.models import Job
from devpilot.jobs.service import lock_key, redispatch
from devpilot.knowledge.indexing import locked_index
from devpilot.llm.models import ModelCall


async def recover_once(settings: Settings, *, now: datetime | None = None) -> int:
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(seconds=settings.job_stale_seconds)
    engine = create_engine(settings)
    factory = create_session_factory(engine)
    recovered = 0
    try:
        async with factory() as session:
            ids = list(
                await session.scalars(
                    select(Job.id)
                    .where(
                        Job.kind == "document_index",
                        ((Job.status == "running") & (Job.heartbeat_at < cutoff))
                        | ((Job.status == "dispatched") & (Job.dispatched_at < cutoff)),
                    )
                    .limit(100)
                )
            )
        for job_id in ids:
            async with engine.connect() as lease:
                acquired = await lease.scalar(
                    text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key(job_id)}
                )
                await lease.commit()
                if not acquired:
                    continue
                try:
                    async with locked_index(factory, job_id) as rows:
                        if rows is None or rows.job.status not in {"running", "dispatched"}:
                            continue
                        seen = (
                            rows.job.heartbeat_at
                            if rows.job.status == "running"
                            else rows.job.dispatched_at
                        )
                        if seen is None or seen >= cutoff:
                            continue
                        if rows.document.deleted_at:
                            rows.job.status = "cancelled"
                            rows.version.index_status = "discarded"
                        elif rows.job.recoveries >= settings.job_max_recoveries:
                            rows.job.status = rows.version.index_status = "failed"
                            rows.job.last_error = rows.version.error_code = "RECOVERY_LIMIT"
                        else:
                            redispatch(rows.session, rows.job, recovery=True)
                            rows.version.index_status = "pending"
                            rows.version.error_code = None
                            recovered += 1
                        await rows.session.execute(
                            update(ModelCall)
                            .where(ModelCall.job_id == job_id, ModelCall.status == "running")
                            .values(status="failed", error_code="WORKER_INTERRUPTED")
                        )
                finally:
                    await lease.execute(
                        text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key(job_id)}
                    )
                    await lease.commit()
        return recovered
    finally:
        await engine.dispose()
