from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from devpilot.config import Settings
from devpilot.db import create_engine, create_session_factory
from devpilot.runs.models import Run, RunEvent


def append_event(
    session: AsyncSession,
    run: Run,
    kind: str,
    payload: dict[str, Any],
    *,
    event_key: str | None = None,
) -> None:
    run.last_seq += 1
    run.revision += 1
    session.add(
        RunEvent(
            run_id=run.id,
            seq=run.last_seq,
            type=kind,
            payload=payload,
            event_key=event_key or f"{run.execution_generation}:{kind}:{run.last_seq}",
        )
    )


async def prune_events(settings: Settings, *, now: datetime | None = None) -> int:
    cutoff = (now or datetime.now(UTC)) - timedelta(days=settings.event_retention_days)
    engine = create_engine(settings)
    removed = 0
    try:
        async with create_session_factory(engine)() as session, session.begin():
            runs = await session.scalars(
                select(Run)
                .where(Run.status.in_(["succeeded", "failed", "cancelled"]))
                .where(
                    select(RunEvent.seq)
                    .where(RunEvent.run_id == Run.id, RunEvent.created_at < cutoff)
                    .exists()
                )
                .order_by(Run.created_at)
                .limit(100)
                .with_for_update(skip_locked=True)
            )
            for run in runs:
                events = list(
                    await session.scalars(
                        select(RunEvent).where(RunEvent.run_id == run.id).order_by(RunEvent.seq)
                    )
                )
                boundary = run.events_min_seq
                for event in events:
                    if event.seq != boundary or event.created_at >= cutoff:
                        break
                    boundary += 1
                if boundary > run.events_min_seq:
                    await session.execute(
                        delete(RunEvent).where(RunEvent.run_id == run.id, RunEvent.seq < boundary)
                    )
                    removed += boundary - run.events_min_seq
                    run.events_min_seq = boundary
                    run.revision += 1
        return removed
    finally:
        await engine.dispose()
