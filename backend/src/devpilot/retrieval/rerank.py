import asyncio
import json
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from devpilot.config import Settings
from devpilot.llm.client import ChatClient
from devpilot.llm.ledger import Factory, recorded_completion
from devpilot.llm.schemas import ChatMessage
from devpilot.retrieval.schemas import SearchResult

PROMPT_PATH = Path(__file__).parents[1] / "agent/prompts/rerank.v1.md"


class Grade(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    chunk_id: str
    grade: int = Field(ge=0, le=3)


class Grades(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    grades: list[Grade] = Field(min_length=1, max_length=10)


async def rerank(
    result: SearchResult,
    query: str,
    factory: Factory,
    settings: Settings,
    client: ChatClient,
    *,
    run_id: UUID | None = None,
    job_id: UUID | None = None,
) -> SearchResult:
    if not result.hits:
        return result
    scores: dict[str, int] = {}
    try:
        for offset in range(0, len(result.hits), 10):
            batch = result.hits[offset : offset + 10]
            messages = [
                ChatMessage(role="system", content=PROMPT_PATH.read_text(encoding="utf-8")),
                ChatMessage(
                    role="user",
                    content=json.dumps(
                        {
                            "query": query,
                            "sources": [
                                {"chunk_id": str(item.chunk_id), "text": item.excerpt}
                                for item in batch
                            ],
                        },
                        ensure_ascii=False,
                    ),
                ),
            ]
            async with asyncio.timeout(settings.rerank_timeout_seconds):
                reply = await recorded_completion(
                    factory,
                    settings,
                    client,
                    messages,
                    Grades,
                    purpose="rerank",
                    prompt_version="rerank.v1",
                    run_id=run_id,
                    job_id=job_id,
                    max_tokens=900,
                )
            grades = Grades.model_validate(reply.structured)
            ids = [item.chunk_id for item in grades.grades]
            if len(ids) != len(set(ids)) or set(ids) != {str(item.chunk_id) for item in batch}:
                raise ValueError("Rerank candidate mismatch")
            scores.update({item.chunk_id: item.grade for item in grades.grades})
    except Exception as error:
        warning = "RERANK_TIMEOUT" if isinstance(error, TimeoutError) else "RERANK_UNAVAILABLE"
        return result.model_copy(update={"warnings": [*result.warnings, warning]})
    ordered = sorted(
        enumerate(result.hits), key=lambda pair: (-scores[str(pair[1].chunk_id)], pair[0])
    )
    return result.model_copy(update={"hits": [item for _, item in ordered]})
