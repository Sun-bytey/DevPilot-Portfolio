"""Single Agent budgets, bounded tool observations and issue evidence.

Revision ID: 0007_single_agent
Revises: 0006_persistent_rag
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0007_single_agent"
down_revision = "0006_persistent_rag"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "runs", sa.Column("usage_totals", postgresql.JSONB(), nullable=False, server_default="{}")
    )
    op.alter_column("evidence", "source_id", nullable=True)
    op.alter_column("evidence", "version_id", nullable=True)
    op.add_column(
        "evidence", sa.Column("issue_id", sa.Uuid(), sa.ForeignKey("issues.id"), nullable=True)
    )
    op.create_check_constraint(
        "ck_evidence_source_kind",
        "evidence",
        "(kind = 'document' AND source_id IS NOT NULL AND version_id IS NOT NULL AND issue_id IS NULL) OR "
        "(kind = 'issue' AND source_id IS NULL AND version_id IS NULL AND issue_id IS NOT NULL)",
    )
    op.create_table(
        "tool_observations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("call_id", sa.String(200), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("arguments", postgresql.JSONB(), nullable=False),
        sa.Column("result", postgresql.JSONB(), nullable=False),
        sa.Column("execution_generation", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("run_id", "call_id"),
    )
    op.create_index("ix_tool_observations_run_id", "tool_observations", ["run_id"])


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM runs WHERE config_snapshot->>'agent_mode' = 'single') "
            "OR EXISTS (SELECT 1 FROM evidence WHERE kind = 'issue') "
            "OR EXISTS (SELECT 1 FROM tool_observations)"
        )
    ):
        raise RuntimeError("Agent observations exist; downgrade requires a backup plan")
    op.drop_table("tool_observations")
    op.drop_constraint("ck_evidence_source_kind", "evidence", type_="check")
    op.drop_column("evidence", "issue_id")
    op.alter_column("evidence", "source_id", nullable=False)
    op.alter_column("evidence", "version_id", nullable=False)
    op.drop_column("runs", "usage_totals")
