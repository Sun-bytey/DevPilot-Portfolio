import asyncio
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi import Depends
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from devpilot.config import Settings, get_settings
from devpilot.db import create_session_factory, get_session, transaction
from devpilot.main import create_app

pytestmark = pytest.mark.integration


async def test_transactions_and_concurrent_sessions(database_engine: AsyncEngine) -> None:
    factory = create_session_factory(database_engine)
    async with database_engine.begin() as connection:
        await connection.execute(text("CREATE TABLE transaction_probe (id int PRIMARY KEY)"))
    async with transaction(factory) as session:
        await session.execute(text("INSERT INTO transaction_probe VALUES (1)"))
    with pytest.raises(RuntimeError, match="rollback"):
        async with transaction(factory) as session:
            await session.execute(text("INSERT INTO transaction_probe VALUES (2)"))
            raise RuntimeError("rollback")
    with pytest.raises(asyncio.CancelledError):
        async with transaction(factory) as session:
            await session.execute(text("INSERT INTO transaction_probe VALUES (3)"))
            raise asyncio.CancelledError
    async with factory() as session:
        assert list((await session.scalars(text("SELECT id FROM transaction_probe"))).all()) == [1]

    entered = asyncio.Event()
    observed = asyncio.Event()
    sessions = []

    async def writer() -> None:
        async with transaction(factory) as session:
            sessions.append(session)
            await session.execute(text("INSERT INTO transaction_probe VALUES (4)"))
            entered.set()
            await asyncio.wait_for(observed.wait(), timeout=5)

    async def reader() -> None:
        await asyncio.wait_for(entered.wait(), timeout=5)
        async with transaction(factory) as session:
            sessions.append(session)
            assert await session.scalar(text("SELECT count(*) FROM transaction_probe")) == 1
            observed.set()

    await asyncio.gather(writer(), reader())
    assert sessions[0] is not sessions[1]
    async with factory() as session:
        assert await session.scalar(text("SELECT count(*) FROM transaction_probe")) == 2


async def test_redis_roundtrip_and_readiness(
    migrated_settings: Settings, redis_client: Redis
) -> None:
    key = "devpilot:s01:test:" + uuid4().hex
    try:
        assert await redis_client.set(key, "中文基础测试", ex=30)
        assert await redis_client.get(key) == "中文基础测试".encode()
        assert 0 < await redis_client.ttl(key) <= 30
    finally:
        await redis_client.delete(key)
    app = create_app(migrated_settings)
    async with app.router.lifespan_context(app):
        engine = app.state.engine
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for _ in range(2):
                response = await client.get("/api/v1/health/ready")
                assert response.status_code == 200
                assert response.json()["checks"]["redis"] == "ok"
            assert app.state.engine is engine
            assert engine.pool.checkedout() == 0
    assert app.state.chat_client._http.is_closed


async def test_request_session_rolls_back_without_service_commit(
    database_settings: Settings,
) -> None:
    app = create_app(database_settings)

    @app.post("/__test/uncommitted")
    async def uncommitted(
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> dict[str, bool]:
        await session.execute(text("INSERT INTO request_probe VALUES (1)"))
        return {"received": True}

    async with app.router.lifespan_context(app):
        engine = app.state.engine
        async with engine.begin() as connection:
            await connection.execute(text("CREATE TABLE request_probe (id int)"))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.post("/__test/uncommitted")).status_code == 200
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT count(*) FROM request_probe")) == 0


async def test_readiness_reports_dependency_failure(database_settings: Settings) -> None:
    from pydantic import SecretStr

    settings = database_settings.model_copy(
        update={
            "redis_url": SecretStr("redis://127.0.0.1:1/0"),
            "database_url": SecretStr("postgresql+psycopg://none:none@127.0.0.1:1/none"),
        }
    )
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.get("/api/v1/health/live")).status_code == 200
        response = await client.get("/api/v1/health/ready")
        assert response.status_code == 503
        assert set(response.json()["checks"].values()) == {"unavailable"}
        assert "none:none" not in response.text


async def test_alembic_entry_on_isolated_schema(
    database_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", database_settings.database_url.get_secret_value())
    get_settings.cache_clear()
    configuration = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    try:
        # Alembic's synchronous connection executes in a separate thread.
        await asyncio.to_thread(command.upgrade, configuration, "head")
        await asyncio.to_thread(command.check, configuration)
    finally:
        get_settings.cache_clear()
