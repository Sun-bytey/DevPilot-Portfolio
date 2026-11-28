"""Cumulative execution time, safe retry classification and retained event boundary."""

import sqlalchemy as sa
from alembic import op

revision = "0009_run_recovery"
down_revision = "0008_approvals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "runs", sa.Column("active_seconds", sa.Float(), nullable=False, server_default="0")
    )
    op.add_column(
        "runs", sa.Column("events_min_seq", sa.Integer(), nullable=False, server_default="1")
    )
    op.add_column(
        "runs", sa.Column("recoverable", sa.Boolean(), nullable=False, server_default="false")
    )
    op.create_check_constraint(
        "ck_run_recovery_counters",
        "runs",
        "active_seconds >= 0 AND events_min_seq >= 1 AND events_min_seq <= last_seq + 1",
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM runs WHERE recoverable OR active_seconds > 0 OR events_min_seq > 1)"
        )
    ):
        raise RuntimeError("Recovery records exist; downgrade requires a backup plan")
    op.drop_constraint("ck_run_recovery_counters", "runs", type_="check")
    for name in ("recoverable", "events_min_seq", "active_seconds"):
        op.drop_column("runs", name)
