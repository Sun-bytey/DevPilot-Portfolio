import asyncio
from uuid import UUID

from celery.signals import worker_process_shutdown

from devpilot.config import get_settings
from devpilot.knowledge.indexing import execute_index
from devpilot.llm.client import ChatClient
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.runs.runner import execute_rag
from devpilot.worker import app

_runner: asyncio.Runner | None = None
_embedding: EmbeddingClient | None = None
_chat: ChatClient | None = None


@app.task(name="devpilot.rag_run", ignore_result=True)  # type: ignore[untyped-decorator]
def rag_run(job_id: str, generation: int) -> None:
    global _runner, _embedding, _chat
    if _runner is None:
        _runner = asyncio.Runner()
        _embedding = EmbeddingClient(get_settings())
    if _chat is None:
        _chat = ChatClient(get_settings())
    _runner.run(execute_rag(UUID(job_id), generation, embedding=_embedding, chat=_chat))


@app.task(name="devpilot.index_document", ignore_result=True)  # type: ignore[untyped-decorator]
def index_document(job_id: str, generation: int) -> None:
    global _runner, _embedding
    if _runner is None:
        _runner = asyncio.Runner()
        _embedding = EmbeddingClient(get_settings())
    _runner.run(execute_index(UUID(job_id), generation, embedding=_embedding))


@worker_process_shutdown.connect  # type: ignore[untyped-decorator]
def close_runtime(**kwargs: object) -> None:
    global _runner, _embedding, _chat
    if _runner:
        if _chat is not None:
            _runner.run(_chat.aclose())
        _runner.close()
        _runner = None
        _embedding = None
        _chat = None
