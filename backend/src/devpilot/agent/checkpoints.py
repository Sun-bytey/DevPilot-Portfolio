import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from sqlalchemy import text
from sqlalchemy.engine import make_url

from devpilot.config import Settings
from devpilot.db import create_engine


def checkpoint_schema(business_schema: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,49}", business_schema):
        raise ValueError("Unsupported business schema for checkpoint isolation")
    return (
        "devpilot_checkpoints" if business_schema == "public" else business_schema + "_checkpoints"
    )


@asynccontextmanager
async def saver(
    settings: Settings, *, initialize: bool = False
) -> AsyncIterator[AsyncPostgresSaver]:
    engine = create_engine(settings)
    try:
        async with engine.begin() as connection:
            business = str(await connection.scalar(text("SELECT current_schema()")))
            schema = checkpoint_schema(business)
            if initialize:
                await connection.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
        url = make_url(settings.database_url.get_secret_value()).set(drivername="postgresql")
        async with await AsyncConnection.connect(
            url.render_as_string(hide_password=False),
            autocommit=True,
            prepare_threshold=0,
            row_factory=dict_row,
            options=f"-csearch_path={schema}",
            connect_timeout=3,
        ) as connection:
            checkpointer = AsyncPostgresSaver(
                connection,
                serde=JsonPlusSerializer(pickle_fallback=False, allowed_msgpack_modules=[]),
            )
            if initialize:
                await checkpointer.setup()
            yield checkpointer
    finally:
        await engine.dispose()


async def initialize_checkpoints(settings: Settings) -> None:
    async with saver(settings, initialize=True) as checkpointer:
        # setup() is idempotent and is called only by the migration entrypoint.
        assert checkpointer is not None


async def inspect_checkpoint(settings: Settings, run_id: str) -> dict[str, Any] | None:
    async with saver(settings) as checkpointer:
        value = await checkpointer.aget_tuple({"configurable": {"thread_id": run_id}})
        return dict(value.checkpoint) if value else None
