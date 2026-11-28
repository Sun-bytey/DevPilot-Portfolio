import asyncio
import sys
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from backend.tests.identity_support import encoded_password as encoded_password
from backend.tests.identity_support import harness as harness
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine

from devpilot.agent.checkpoints import checkpoint_schema, initialize_checkpoints
from devpilot.config import Settings, get_settings
from devpilot.db import create_engine


def pytest_asyncio_loop_factories() -> Mapping[str, Callable[[], asyncio.AbstractEventLoop]]:
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    return {"database_compatible": factory}


@pytest.fixture
async def database_settings() -> AsyncIterator[Settings]:
    settings = get_settings()
    admin = create_engine(settings)
    schema = "s01_test_" + uuid4().hex
    try:
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    except Exception:
        await admin.dispose()
        pytest.fail(
            "Real PostgreSQL unavailable; start DevPilot postgres before integration tests.",
            pytrace=False,
        )
    url = make_url(settings.database_url.get_secret_value()).update_query_dict(
        {"options": f"-csearch_path={schema}"}
    )
    isolated = settings.model_copy(
        update={
            "database_url": type(settings.database_url)(url.render_as_string(hide_password=False))
        }
    )
    try:
        yield isolated
    finally:
        # The name is generated here, never supplied by configuration or a test parameter.
        assert schema.startswith("s01_test_") and len(schema) == 41
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            cp_schema = checkpoint_schema(schema)
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{cp_schema}" CASCADE'))
        await admin.dispose()


@pytest.fixture
async def database_engine(database_settings: Settings) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(database_settings)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def migrated_settings(database_settings: Settings) -> Settings:
    configuration = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    configuration.attributes["database_url"] = database_settings.database_url.get_secret_value()
    await asyncio.to_thread(command.upgrade, configuration, "head")
    await initialize_checkpoints(database_settings)
    return database_settings


@pytest.fixture
async def redis_client() -> AsyncIterator[Redis]:
    client: Redis = Redis.from_url(get_settings().redis_url.get_secret_value(), socket_timeout=3)
    try:
        await client.ping()
    except Exception:
        await client.aclose()
        pytest.fail(
            "Real Redis unavailable; start DevPilot redis before integration tests.", pytrace=False
        )
    try:
        yield client
    finally:
        await client.aclose()
