import hashlib
from datetime import UTC, datetime
from typing import cast
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from devpilot.jobs.models import Job, JobOutbox


def lock_key(job_id: UUID) -> int:
    return int.from_bytes(hashlib.blake2b(job_id.bytes, digest_size=8).digest(), signed=True)


class JobSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    space_id: UUID
    resource_id: UUID
    status: str
    attempts: int
    dispatch_generation: int
    execution_generation: int
    total_chunks: int
    completed_chunks: int
    last_error: str | None
    next_attempt_at: datetime
    heartbeat_at: datetime | None


async def enqueue_index(session: AsyncSession, space_id: UUID, version_id: UUID) -> Job:
    job = Job(id=uuid4(), space_id=space_id, resource_id=version_id)
    session.add(job)
    await session.flush()
    session.add(JobOutbox(job_id=job.id, generation=job.dispatch_generation))
    return job


def redispatch(session: AsyncSession, job: Job, *, recovery: bool = False) -> None:
    job.dispatch_generation += 1
    job.status = "pending"
    job.dispatched_at = None
    job.heartbeat_at = None
    job.worker_identity = None
    job.next_attempt_at = datetime.now(UTC)
    job.last_error = None
    job.total_chunks = job.completed_chunks = 0
    job.recoveries = job.recoveries + 1 if recovery else 0
    session.add(JobOutbox(job_id=job.id, generation=job.dispatch_generation))


async def version_job(session: AsyncSession, version_id: UUID) -> Job | None:
    return cast(
        Job | None,
        await session.scalar(
            select(Job).where(Job.kind == "document_index", Job.resource_id == version_id)
        ),
    )
