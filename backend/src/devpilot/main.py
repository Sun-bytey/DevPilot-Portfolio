import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.engine import make_url

from devpilot.api import router
from devpilot.auth.routes import router as auth_router
from devpilot.config import Settings, get_settings
from devpilot.conversations.routes import router as conversations_router
from devpilot.db import create_engine, create_session_factory
from devpilot.errors import ErrorResponse, RequestContextMiddleware, install_error_handlers
from devpilot.issues.routes import router as issues_router
from devpilot.knowledge.routes import router as knowledge_router
from devpilot.knowledge.storage import UploadLimitMiddleware
from devpilot.llm.client import ChatClient
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.logging import configure_logging
from devpilot.memory.routes import router as memory_router
from devpilot.retrieval.routes import router as retrieval_router
from devpilot.runs.routes import router as runs_router
from devpilot.spaces.routes import router as spaces_router


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        configuration = settings or get_settings()
        database_url = configuration.database_url.get_secret_value()
        redis_url = configuration.redis_url.get_secret_value()
        configure_logging(
            configuration.log_level,
            (
                database_url,
                redis_url,
                make_url(database_url).password or "",
                configuration.llm_api_key.get_secret_value(),
            ),
        )
        engine = create_engine(configuration)
        client: Redis = Redis.from_url(
            redis_url,
            socket_connect_timeout=3,
            socket_timeout=3,
        )
        application.state.engine = engine
        application.state.settings = configuration
        application.state.auth_hash_slots = asyncio.Semaphore(2)
        application.state.session_factory = create_session_factory(engine)
        application.state.redis = client
        chat = ChatClient(configuration)
        application.state.chat_client = chat
        application.state.embedding_client = EmbeddingClient(configuration)
        try:
            yield
        finally:
            await chat.aclose()
            await client.aclose()
            await engine.dispose()

    application = FastAPI(title="DevPilot", version="0.0.1", lifespan=lifespan)
    application.add_middleware(UploadLimitMiddleware)
    application.add_middleware(RequestContextMiddleware)
    install_error_handlers(application)
    application.include_router(router)
    errors: dict[int | str, dict[str, Any]] = {
        code: {"model": ErrorResponse}
        for code in (400, 401, 403, 404, 409, 410, 413, 422, 429, 500, 503)
    }
    application.include_router(auth_router, prefix="/api/v1", responses=errors)
    application.include_router(spaces_router, prefix="/api/v1", responses=errors)
    application.include_router(issues_router, prefix="/api/v1", responses=errors)
    application.include_router(knowledge_router, prefix="/api/v1", responses=errors)
    application.include_router(conversations_router, prefix="/api/v1", responses=errors)
    application.include_router(retrieval_router, prefix="/api/v1", responses=errors)
    application.include_router(runs_router, prefix="/api/v1", responses=errors)
    application.include_router(memory_router, prefix="/api/v1", responses=errors)
    return application


app = create_app()
