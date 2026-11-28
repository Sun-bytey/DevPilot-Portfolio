"""Immutable pricing and attempt metering for new model calls."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0011_call_metering"
down_revision = "0010_conversation_memory"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("model_calls", sa.Column("metering", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM model_calls WHERE metering IS NOT NULL)")
    ):
        raise RuntimeError("Call metering exists; downgrade requires a backup plan")
    op.drop_column("model_calls", "metering")
