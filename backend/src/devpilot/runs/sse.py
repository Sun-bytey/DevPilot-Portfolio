import asyncio
import json
import time
from collections.abc import AsyncIterator
from uuid import UUID

from fastapi import Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from devpilot.auth.dependencies import resolve_actor
from devpilot.auth.sessions import COOKIE_NAME, find_session
from devpilot.errors import AppError
from devpilot.runs.models import Run, RunEvent
from devpilot.runs.service import get_owned

EVENT_TYPES = {
    "queued": "run.queued",
    "running": "run.started",
    "planned": "plan.updated",
    "tool_started": "tool.started",
    "tool_completed": "tool.completed",
    "tool_failed": "tool.failed",
    "succeeded": "run.completed",
    "failed": "run.failed",
    "cancelled": "run.cancelled",
}


async def read_events(request: Request, rid: UUID, cursor: int) -> tuple[list[RunEvent], bool]:
    async with request.app.state.session_factory() as session, session.begin():
        current = await find_session(session, request.cookies.get(COOKIE_NAME))
        if current is None:
            raise AppError("AUTH_REQUIRED", "请重新登录。", status_code=401)
        run, _ = await get_owned(session, current.user_id, rid)
        await resolve_actor(session, current.user_id, run.space_id, lock=True)
        run = await session.scalar(
            select(Run)
            .where(Run.id == rid)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        assert run is not None
        if cursor < run.events_min_seq - 1:
            raise AppError(
                "EVENT_HISTORY_EXPIRED", "部分事件历史已过期，请重新读取运行快照。", status_code=410
            )
        if cursor > run.last_seq:
            raise AppError("EVENT_CURSOR_INVALID", "事件位置无效，请刷新运行。", status_code=409)
        rows = list(
            await session.scalars(
                select(RunEvent)
                .where(RunEvent.run_id == rid, RunEvent.seq > cursor)
                .order_by(RunEvent.seq)
                .limit(100)
            )
        )
        terminal = run.status in {"succeeded", "failed", "cancelled"}
        return rows, terminal and (not rows or rows[-1].seq == run.last_seq)


async def stream(request: Request, rid: UUID, cursor: int) -> AsyncIterator[str]:
    heartbeat = time.monotonic()
    while not await request.is_disconnected():
        try:
            rows, done = await read_events(request, rid, cursor)
        except AppError as error:
            yield "event: access.closed\ndata: " + json.dumps({"code": error.code}) + "\n\n"
            return
        for row in rows:
            kind = EVENT_TYPES.get(row.type, row.type)
            data = {
                "schema_version": 1,
                "run_id": str(rid),
                "seq": row.seq,
                "timestamp": row.created_at.isoformat(),
                "payload": row.payload,
            }
            yield f"id: {row.seq}\nevent: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            cursor = row.seq
        if done:
            return
        if time.monotonic() - heartbeat >= 15:
            yield ": heartbeat\n\n"
            heartbeat = time.monotonic()
        await asyncio.sleep(1)


async def response(request: Request, rid: UUID, after_seq: int) -> StreamingResponse:
    supplied = request.headers.get("last-event-id")
    if supplied is not None:
        if not supplied.isascii() or not supplied.isdecimal() or len(supplied) > 12:
            raise AppError("EVENT_CURSOR_INVALID", "事件位置无效，请刷新运行。", status_code=422)
        after_seq = int(supplied)
    await read_events(request, rid, after_seq)
    return StreamingResponse(
        stream(request, rid, after_seq),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
