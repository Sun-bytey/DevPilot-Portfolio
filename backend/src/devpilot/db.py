from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib import import_module

from fastapi import Request
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from devpilot.config import Settings, get_settings


class Base(DeclarativeBase):
    pass


SCHEMA_REVISION = "0011_call_metering"


def load_models() -> None:
    for module in (
        "auth.models",
        "spaces.models",
        "audit.models",
        "idempotency",
        "issues.models",
        "knowledge.models",
        "jobs.models",
        "llm.models",
        "conversations.models",
        "runs.models",
        "memory.models",
    ):
        import_module(f"devpilot.{module}")


def create_engine(settings: Settings | None = None) -> AsyncEngine:
    configuration = settings or get_settings()
    return create_async_engine(
        configuration.database_url.get_secret_value(),
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={"connect_timeout": 3},
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


@asynccontextmanager
async def transaction(factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    """Own the transaction; commit on success and roll back on exception/cancellation."""
    async with factory() as session, session.begin():
        yield session


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Provide a request-local session; the service explicitly owns begin/commit."""
    factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with factory() as session:
        yield session
