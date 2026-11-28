"""Create manual issues, immutable revisions, comments and global issue numbers."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003_manual_issues"
down_revision: str | None = "0002_identity_integrity"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE SEQUENCE issue_number_seq AS bigint START WITH 1")
    op.execute("""
        CREATE FUNCTION next_issue_no() RETURNS text LANGUAGE plpgsql AS $$
        DECLARE value text;
        BEGIN
            value := nextval('issue_number_seq')::text;
            RETURN 'DP-' || lpad(value, greatest(6, length(value)), '0');
        END $$
    """)
    op.create_table(
        "issues",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("space_id", sa.Uuid(), sa.ForeignKey("spaces.id"), nullable=False),
        sa.Column(
            "issue_no",
            sa.String(32),
            nullable=False,
            unique=True,
            server_default=sa.text("next_issue_no()"),
        ),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("reproduction_steps", postgresql.JSONB(), nullable=False),
        sa.Column("acceptance_criteria", postgresql.JSONB(), nullable=False),
        sa.Column("priority", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="open"),
        sa.Column("creator_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("assignee_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("source_approval_id", sa.Uuid(), nullable=True, unique=True),
        sa.Column("metadata", postgresql.JSONB(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "status IN ('open','in_progress','resolved','closed')", name="ck_issue_status"
        ),
        sa.CheckConstraint(
            "priority IN ('low','medium','high','critical')", name="ck_issue_priority"
        ),
        sa.CheckConstraint("revision > 0", name="ck_issue_revision"),
        sa.CheckConstraint("char_length(title) BETWEEN 5 AND 120", name="ck_issue_title"),
        sa.CheckConstraint(
            "char_length(description) BETWEEN 1 AND 10000", name="ck_issue_description"
        ),
    )
    op.create_index("ix_issues_space_created", "issues", ["space_id", "created_at", "id"])
    op.create_index(
        "ix_issues_space_status_created", "issues", ["space_id", "status", "created_at", "id"]
    )
    op.create_index("ix_issues_space_assignee", "issues", ["space_id", "assignee_id"])
    op.create_index(
        "uq_issues_seed_key",
        "issues",
        ["space_id", sa.text("(metadata ->> 'seed_key')")],
        unique=True,
        postgresql_where=sa.text("metadata ->> 'origin' = 'seed'"),
    )
    op.create_table(
        "issue_revisions",
        sa.Column("issue_id", sa.Uuid(), sa.ForeignKey("issues.id"), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("reason", sa.String(1000), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_table(
        "issue_comments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("issue_id", sa.Uuid(), sa.ForeignKey("issues.id"), nullable=False),
        sa.Column("author_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("char_length(body) BETWEEN 1 AND 5000", name="ck_issue_comment_body"),
    )
    op.create_index("ix_issue_comments_created", "issue_comments", ["issue_id", "created_at", "id"])
    op.execute("""
        CREATE FUNCTION protect_issue_history() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'issue history is append-only' USING ERRCODE = '23514';
        END $$
    """)
    for table in ("issue_revisions", "issue_comments"):
        op.execute(
            f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION protect_issue_history()"
        )


def downgrade() -> None:
    for table in ("issue_comments", "issue_revisions", "issues"):
        op.drop_table(table)
    op.execute("DROP FUNCTION protect_issue_history()")
    op.execute("DROP FUNCTION next_issue_no()")
    op.execute("DROP SEQUENCE issue_number_seq")
