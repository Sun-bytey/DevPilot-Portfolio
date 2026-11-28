import logging
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy import text

from devpilot.agent.checkpoints import checkpoint_schema
from devpilot.db import SCHEMA_REVISION
from devpilot.errors import ErrorResponse

router = APIRouter(
    prefix="/api/v1",
    responses={
        422: {"model": ErrorResponse},
        500: {"model": ErrorResponse},
    },
)
logger = logging.getLogger(__name__)


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    stage: Literal["S11B"] = "S11B"
    checks: dict[str, str]


@router.get("/health/live")
async def live() -> dict[str, str]:
    return {"status": "ok", "service": "devpilot", "stage": "S11B"}


@router.get(
    "/health/ready", response_model=ReadinessResponse, responses={503: {"model": ReadinessResponse}}
)
async def ready(request: Request) -> JSONResponse:
    checks: dict[str, str] = {}
    engine = request.app.state.engine
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
            version = await connection.scalar(
                text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
            )
            checks["postgresql"] = "ok"
            checks["pgvector"] = str(version) if version else "missing"
            table_exists = await connection.scalar(text("SELECT to_regclass('alembic_version')"))
            current = (
                await connection.scalar(text("SELECT version_num FROM alembic_version"))
                if table_exists
                else None
            )
            checks["migration"] = "ok" if current == SCHEMA_REVISION else "pending"
            schema = checkpoint_schema(
                str(await connection.scalar(text("SELECT current_schema()")))
            )
            tables = [
                await connection.scalar(
                    text("SELECT to_regclass(:table)"), {"table": schema + "." + name}
                )
                for name in [
                    "checkpoints",
                    "checkpoint_blobs",
                    "checkpoint_writes",
                    "checkpoint_migrations",
                ]
            ]
            checks["checkpoints"] = "ok" if all(tables) else "pending"
    except Exception:
        logger.warning("readiness_postgresql_unavailable")
        checks["postgresql"] = "unavailable"
        checks["pgvector"] = "unavailable"
        checks["migration"] = "unavailable"
        checks["checkpoints"] = "unavailable"
    client: Redis = request.app.state.redis
    try:
        await client.ping()
        checks["redis"] = "ok"
    except Exception:
        logger.warning("readiness_redis_unavailable")
        checks["redis"] = "unavailable"
    passed = checks["postgresql"] == checks["redis"] == checks["migration"] == checks[
        "checkpoints"
    ] == "ok" and checks["pgvector"] not in {
        "missing",
        "unavailable",
    }
    return JSONResponse(
        {"status": "ready" if passed else "not_ready", "stage": "S11B", "checks": checks},
        status_code=200 if passed else 503,
    )
