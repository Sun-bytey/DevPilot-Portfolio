from typing import Any

from sqlalchemy import select

from devpilot.agent.context import RunExecutionContext
from devpilot.agent.evidence import save_evidence
from devpilot.agent.tools.schemas import ReadExcerpt, SearchKnowledge, ToolError, ToolResult
from devpilot.errors import AppError
from devpilot.retrieval.schemas import RetrievalConfig, SearchInput
from devpilot.retrieval.service import hit, retrieve, select_context, visible_chunks
from devpilot.runs.models import Evidence
from devpilot.runs.service import available_evidence


async def search_knowledge(context: RunExecutionContext, args: SearchKnowledge) -> ToolResult:
    actor = await context.authorize()
    if (
        args.product_version is not None
        and args.product_version != context.manifest["product_version"]
    ):
        raise AppError("VERSION_SCOPE_MISMATCH", "工具不能改变本次任务的业务版本范围。")
    data = SearchInput(
        query=args.query,
        product_version=context.manifest["product_version"],
        config=RetrievalConfig(mode="hybrid", top_k=args.top_k),
    )
    result = select_context(
        await retrieve(
            context.factory,
            actor,
            data,
            context.settings,
            context.embedding,
            context.redis,
            context.manifest,
            run_id=context.run_id,
            job_id=context.job_id,
        ),
        data,
    )
    entries: list[dict[str, Any]] = []
    for source in result.hits:
        try:
            evidence = await save_evidence(context, source=source)
        except AppError as error:
            if error.code != "EVIDENCE_LIMIT":
                raise
            break
        entries.append(
            {
                "evidence_id": evidence.label,
                "title": source.title,
                "version_id": str(source.version_id),
                "locator": source.locator,
                "excerpt": source.excerpt[:700],
            }
        )
    await context.authorize()
    return ToolResult(
        ok=True,
        data={"hits": entries},
        evidence_ids=[x["evidence_id"] for x in entries],
        truncated=len(entries) != len(result.hits)
        or any(len(s.excerpt) > 700 for s in result.hits),
    )


async def read_document_excerpt(context: RunExecutionContext, args: ReadExcerpt) -> ToolResult:
    actor = await context.authorize()
    async with context.factory() as session, session.begin():
        if args.evidence_id:
            item = await session.scalar(
                select(Evidence).where(
                    Evidence.run_id == context.run_id,
                    Evidence.label == args.evidence_id,
                    Evidence.kind == "document",
                )
            )
            if item is None:
                if context.configuration.get("agent_mode") == "multi":
                    return ToolResult(
                        ok=False,
                        error=ToolError(
                            code="DOCUMENT_EVIDENCE_NOT_FOUND",
                            message="本次运行没有这项文档证据。请使用资料检索返回的文档标签。",
                        ),
                    )
                raise AppError("RESOURCE_NOT_FOUND", "本次运行没有这项文档证据。", status_code=404)
            from devpilot.runs.models import Run

            run = await session.get(Run, context.run_id)
            assert run is not None
            _, sources = await available_evidence(session, actor, run)
            source = sources.get(item.id)
        else:
            rows = await visible_chunks(session, actor, context.manifest)
            matching = [
                (chunk, doc, version)
                for chunk, doc, version in rows
                if version.id == args.version_id and chunk.locator == args.locator
            ]
            source = hit(*matching[0], 0).model_dump(mode="json") if matching else None
    if not source:
        raise AppError("SOURCE_UNAVAILABLE", "原文范围不属于当前可见版本清单。")
    from devpilot.retrieval.schemas import SearchHit

    item = await save_evidence(context, source=SearchHit.model_validate(source))
    await context.authorize()
    return ToolResult(
        ok=True,
        data={"evidence_id": item.label, "excerpt": item.excerpt[:6000], "locator": item.locator},
        evidence_ids=[item.label],
        truncated=len(item.excerpt) > 6000,
    )
