import argparse
import asyncio
import json
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import or_, select

from devpilot.config import PROJECT_ROOT, Settings, get_settings
from devpilot.db import create_engine, create_session_factory, load_models
from devpilot.jobs.models import Job, JobOutbox
from devpilot.jobs.recovery import recover_once
from devpilot.knowledge.models import DocumentVersion
from devpilot.knowledge.storage import FileStorage

Publisher = Callable[[UUID, int], Awaitable[None]]
logger = logging.getLogger(__name__)


async def publish_index(job_id: UUID, generation: int) -> None:
    from devpilot.worker import app

    await asyncio.to_thread(
        app.send_task,
        "devpilot.index_document",
        kwargs={"job_id": str(job_id), "generation": generation},
        queue="index",
        ignore_result=True,
        retry=False,
    )


async def publish_run(job_id: UUID, generation: int) -> None:
    from devpilot.worker import app

    await asyncio.to_thread(
        app.send_task,
        "devpilot.rag_run",
        kwargs={"job_id": str(job_id), "generation": generation},
        queue="agent",
        ignore_result=True,
        retry=False,
    )


async def dispatch_once(
    settings: Settings, publish: Publisher | None = None, *, now: datetime | None = None
) -> int:
    current = now or datetime.now(UTC)
    engine = create_engine(settings)
    factory = create_session_factory(engine)
    messages = []
    try:
        async with factory() as session, session.begin():
            rows = await session.scalars(
                select(JobOutbox)
                .join(Job)
                .where(
                    JobOutbox.published_at.is_(None),
                    JobOutbox.available_at <= current,
                    or_(JobOutbox.lease_until.is_(None), JobOutbox.lease_until < current),
                    JobOutbox.generation == Job.dispatch_generation,
                    Job.kind.in_(["document_index", "rag_run"]),
                    Job.status.in_(["pending", "dispatched", "running"]),
                )
                .order_by(JobOutbox.available_at)
                .limit(20)
                .with_for_update(skip_locked=True, of=JobOutbox)
            )
            for claimed in rows:
                claimed.lease_until = current + timedelta(seconds=30)
                claimed.attempts += 1
                kind = await session.scalar(select(Job.kind).where(Job.id == claimed.job_id))
                messages.append((claimed.id, claimed.job_id, claimed.generation, kind))
        completed = 0
        for outbox_id, job_id, generation, kind in messages:
            error = False
            try:
                publisher = publish or (publish_run if kind == "rag_run" else publish_index)
                await publisher(job_id, generation)
            except Exception:
                error = True
            async with factory() as session, session.begin():
                job = await session.scalar(select(Job).where(Job.id == job_id).with_for_update())
                row = await session.get(JobOutbox, outbox_id)
                if job is None or row is None:
                    continue
                row.lease_until = None
                if error:
                    row.available_at = current + timedelta(
                        seconds=min(30, 2 ** min(row.attempts, 5))
                    )
                    if job.status == "pending" and job.dispatch_generation == generation:
                        job.next_attempt_at = row.available_at
                        job.last_error = "BROKER_UNAVAILABLE"
                else:
                    row.published_at = current
                    if job.status == "pending" and job.dispatch_generation == generation:
                        job.status = "dispatched"
                        job.dispatched_at = current
                        job.last_error = None
                    completed += 1
        return completed
    finally:
        await engine.dispose()


async def clean_orphans(settings: Settings) -> None:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            keys = set(await session.scalars(select(DocumentVersion.object_key)))
        await asyncio.to_thread(FileStorage(settings).cleanup, keys, apply=True)
    finally:
        await engine.dispose()


async def run(once: bool) -> None:
    load_models()
    settings = get_settings()
    recovery_at = cleanup_at = 0.0
    while True:
        try:
            if time.monotonic() >= recovery_at:
                await recover_once(settings)
                from devpilot.runs.runner import fail_stale_runs

                await fail_stale_runs(settings)
                from devpilot.runs.approvals import expire_waiting

                expiry_engine = create_engine(settings)
                try:
                    await expire_waiting(create_session_factory(expiry_engine))
                finally:
                    await expiry_engine.dispose()
                recovery_at = time.monotonic() + 30
            count = await dispatch_once(settings)
            if time.monotonic() >= cleanup_at:
                await clean_orphans(settings)
                from devpilot.runs.events import prune_events

                await prune_events(settings)
                cleanup_at = time.monotonic() + 3600
            health_file = PROJECT_ROOT / "var/dispatcher-heartbeat"
            health_file.parent.mkdir(parents=True, exist_ok=True)
            health_file.touch()
            if once:
                print(json.dumps({"published": count}))
                return
        except Exception:
            logger.error("dispatcher_iteration_failed")
            if once:
                raise RuntimeError(
                    "Dispatcher iteration failed; inspect local service availability"
                ) from None
        await asyncio.sleep(2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="DevPilot reliable outbox dispatcher")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    asyncio.run(
        run(args.once),
        loop_factory=asyncio.SelectorEventLoop
        if sys.platform == "win32"
        else asyncio.new_event_loop,
    )
