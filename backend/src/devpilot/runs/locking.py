from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from devpilot.jobs.models import Job
from devpilot.llm.ledger import Factory
from devpilot.runs.models import Run
from devpilot.spaces.models import Space


@dataclass
class RunRows:
    session: AsyncSession
    run: Run
    job: Job

    def active(self, dispatch: int, execution: int) -> bool:
        return (
            self.job.status == "running"
            and self.run.status == "running"
            and self.job.dispatch_generation == dispatch
            and self.job.execution_generation == self.run.execution_generation == execution
        )


@asynccontextmanager
async def locked_run(factory: Factory, job_id: UUID) -> AsyncIterator[RunRows | None]:
    async with factory() as session, session.begin():
        initial = await session.get(Job, job_id)
        if initial is None or initial.kind != "rag_run":
            yield None
            return
        await session.scalar(select(Space).where(Space.id == initial.space_id).with_for_update())
        run = await session.scalar(
            select(Run)
            .where(Run.id == initial.resource_id, Run.space_id == initial.space_id)
            .with_for_update()
        )
        job = await session.scalar(
            select(Job)
            .where(Job.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        yield RunRows(session, run, job) if run and job else None
