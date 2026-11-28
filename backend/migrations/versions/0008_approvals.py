"""Versioned approvals and their unique issue source.

Revision ID: 0008_approvals
Revises: 0007_single_agent
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0008_approvals"
down_revision = "0007_single_agent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "approval_requests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("approval_group_id", sa.Uuid(), nullable=False),
        sa.Column("draft_revision", sa.Integer(), nullable=False),
        sa.Column("corpus_revision", sa.Integer(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("approved_by", sa.Uuid(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decision_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("issue_id", sa.Uuid(), sa.ForeignKey("issues.id"), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("approval_group_id", "draft_revision"),
        sa.CheckConstraint("draft_revision > 0", name="ck_approval_revision"),
        sa.CheckConstraint(
            "status IN ('preparing','pending','approved','rejected',"
            "'expired','superseded','executed')",
            name="ck_approval_status",
        ),
    )
    op.create_index("ix_approval_requests_run_id", "approval_requests", ["run_id"])
    op.create_index("ix_approval_expiry", "approval_requests", ["status", "expires_at"])
    op.create_index(
        "uq_approval_current",
        "approval_requests",
        ["run_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('preparing','pending','approved')"),
    )
    op.create_foreign_key(
        "fk_issue_approval", "issues", "approval_requests", ["source_approval_id"], ["id"]
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM approval_requests)")):
        raise RuntimeError("Approval history exists; downgrade requires a backup plan")
    op.drop_constraint("fk_issue_approval", "issues", type_="foreignkey")
    op.drop_table("approval_requests")
