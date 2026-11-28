"""Private conversation context and user-confirmed memories."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0010_conversation_memory"
down_revision = "0009_run_recovery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name in ("summary",):
        op.add_column("conversations", sa.Column(name, sa.Text(), nullable=True))
    for name in ("summary_through_message_id", "context_start_message_id"):
        op.add_column("conversations", sa.Column(name, sa.Uuid(), nullable=True))
    op.add_column(
        "conversations",
        sa.Column(
            "summary_source_manifest", postgresql.JSONB(), nullable=False, server_default="{}"
        ),
    )
    op.add_column(
        "runs",
        sa.Column("context_snapshot", postgresql.JSONB(), nullable=False, server_default="{}"),
    )
    op.add_column(
        "runs",
        sa.Column(
            "memory_proposal_attempted", sa.Boolean(), nullable=False, server_default="false"
        ),
    )
    op.create_table(
        "memories",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("space_id", sa.Uuid(), sa.ForeignKey("spaces.id"), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("source_run_id", sa.Uuid(), sa.ForeignKey("runs.id"), nullable=True),
        sa.Column("retired_contents", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "status IN ('candidate','confirmed','deleted')", name="ck_memory_status"
        ),
        sa.CheckConstraint(
            "kind IN ('preference','project_rule') AND revision > 0", name="ck_memory_kind_revision"
        ),
        sa.UniqueConstraint("source_run_id", "content_hash", name="uq_memory_run_content"),
    )
    op.create_index("ix_memories_scope", "memories", ["space_id", "user_id", "created_at", "id"])


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM memories) OR EXISTS "
            "(SELECT 1 FROM conversations WHERE summary IS NOT NULL "
            "OR context_start_message_id IS NOT NULL) OR EXISTS "
            "(SELECT 1 FROM runs WHERE context_snapshot <> '{}'::jsonb)"
        )
    ):
        raise RuntimeError("Conversation memory exists; downgrade requires a backup plan")
    op.drop_table("memories")
    for name in ("context_snapshot", "memory_proposal_attempted"):
        op.drop_column("runs", name)
    for name in (
        "summary",
        "summary_through_message_id",
        "context_start_message_id",
        "summary_source_manifest",
    ):
        op.drop_column("conversations", name)
