from logging.config import fileConfig
from typing import Any

from alembic import context
from pgvector.sqlalchemy import Vector
from sqlalchemy import create_engine, pool
from sqlalchemy.dialects.postgresql.base import ischema_names

from devpilot.config import get_settings
from devpilot.db import Base, load_models

if context.config.config_file_name:
    fileConfig(context.config.config_file_name, disable_existing_loggers=False)
load_models()
target_metadata = Base.metadata
ischema_names.setdefault("public.vector", Vector)


def compare_vector_type(
    context: Any,
    inspected_column: Any,
    metadata_column: Any,
    inspected_type: Any,
    metadata_type: Any,
) -> bool | None:
    if isinstance(inspected_type, Vector) and isinstance(metadata_type, Vector):
        return bool(inspected_type.dim != metadata_type.dim)
    return None


url = (
    context.config.attributes.get("database_url") or get_settings().database_url.get_secret_value()
)

if context.is_offline_mode():
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = create_engine(url, poolclass=pool.NullPool, hide_parameters=True)
    try:
        with engine.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                compare_type=compare_vector_type,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()
