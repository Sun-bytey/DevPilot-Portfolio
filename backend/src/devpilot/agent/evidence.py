import hashlib
import json
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select

from devpilot.agent.context import RunExecutionContext
from devpilot.errors import AppError
from devpilot.retrieval.schemas import SearchHit
from devpilot.runs.locking import locked_run
from devpilot.runs.models import Evidence


def issue_excerpt(snapshot: dict[str, Any]) -> str:
    selected = {
        key: snapshot[key]
        for key in (
            "id",
            "issue_no",
            "title",
            "description",
            "reproduction_steps",
            "acceptance_criteria",
            "priority",
            "status",
            "revision",
        )
    }
    return json.dumps(selected, ensure_ascii=False, sort_keys=True)


async def save_evidence(
    context: RunExecutionContext,
    *,
    source: SearchHit | None = None,
    issue_id: UUID | None = None,
    snapshot: dict[str, Any] | None = None,
) -> Evidence:
    await context.authorize()
    async with locked_run(context.factory, context.job_id) as rows:
        if rows is None or not rows.active(context.dispatch, context.execution):
            raise AppError("EXECUTION_SUPERSEDED", "任务执行权已变化。")
        items = list(
            await rows.session.scalars(select(Evidence).where(Evidence.run_id == context.run_id))
        )
        for item in items:
            if source and item.source_id == source.chunk_id:
                return item
            if (
                snapshot
                and item.issue_id == issue_id
                and item.source_revision == snapshot["revision"]
            ):
                return item
        if len(items) >= 8:
            raise AppError("EVIDENCE_LIMIT", "本次运行最多保留 8 项证据，请使用已有证据。")
        excerpt = source.excerpt if source else issue_excerpt(snapshot or {})
        item = Evidence(
            id=uuid4(),
            run_id=context.run_id,
            label=f"E{len(items) + 1}",
            kind="document" if source else "issue",
            source_id=source.chunk_id if source else None,
            version_id=source.version_id if source else None,
            issue_id=issue_id,
            source_revision=source.version_no if source else (snapshot or {})["revision"],
            locator=source.locator
            if source
            else {"kind": "issue", "revision": (snapshot or {})["revision"]},
            excerpt=excerpt,
            content_hash=hashlib.sha256(excerpt.encode()).hexdigest(),
        )
        rows.session.add(item)
        await rows.session.flush()
        return item
