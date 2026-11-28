"""Create accounts, sessions, spaces, membership, audit and idempotency facts."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_accounts_spaces"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("username", sa.String(64), nullable=False, unique=True),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_table(
        "auth_sessions",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("csrf_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_auth_sessions_user_id", "auth_sessions", ["user_id"])
    op.create_index("ix_auth_sessions_expires_at", "auth_sessions", ["expires_at"])
    op.create_table(
        "spaces",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("default_product_version", sa.String(100), nullable=True),
        sa.Column("active_embedding_profile", sa.String(200), nullable=True),
        sa.Column("corpus_revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("acl_revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("revision > 0 AND acl_revision > 0", name="ck_space_revisions"),
    )
    op.create_index("ix_spaces_owner_id", "spaces", ["owner_id"])
    op.create_table(
        "space_members",
        sa.Column(
            "space_id", sa.Uuid(), sa.ForeignKey("spaces.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("role", sa.String(20), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("memory_revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "role IN ('owner','maintainer','member','viewer')", name="ck_member_role"
        ),
        sa.CheckConstraint("revision > 0 AND memory_revision >= 0", name="ck_member_revisions"),
    )
    op.create_index(
        "uq_space_owner",
        "space_members",
        ["space_id"],
        unique=True,
        postgresql_where=sa.text("role = 'owner'"),
    )
    op.create_index("ix_space_members_user", "space_members", ["user_id", "space_id"])
    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("space_id", sa.Uuid(), sa.ForeignKey("spaces.id"), nullable=True),
        sa.Column("action", sa.String(80), nullable=False),
        sa.Column("resource_type", sa.String(40), nullable=False),
        sa.Column("resource_id", sa.Uuid(), nullable=False),
        sa.Column("metadata", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_audit_space_created", "audit_logs", ["space_id", "created_at", "id"])
    op.create_table(
        "idempotency_records",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("scope", sa.String(200), nullable=False),
        sa.Column("key", sa.String(100), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("resource_id", sa.Uuid(), nullable=False),
        sa.Column("response_code", sa.Integer(), nullable=False),
        sa.Column("response_body", postgresql.JSONB(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "scope", "key", name="uq_idempotency_scope_key"),
    )
    op.create_index("ix_idempotency_records_expires_at", "idempotency_records", ["expires_at"])
    op.execute("""
        CREATE FUNCTION assert_space_owner() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE sid uuid; actual_owner uuid; owner_count integer;
        BEGIN
            IF TG_TABLE_NAME = 'spaces' THEN sid := NEW.id;
            ELSE sid := COALESCE(NEW.space_id, OLD.space_id); END IF;
            SELECT owner_id INTO actual_owner FROM spaces WHERE id = sid;
            IF NOT FOUND THEN RETURN NULL; END IF;
            SELECT count(*) INTO owner_count FROM space_members
                WHERE space_id = sid AND role = 'owner';
            IF owner_count <> 1 OR NOT EXISTS (
                SELECT 1 FROM space_members
                WHERE space_id = sid AND user_id = actual_owner AND role = 'owner'
            ) THEN
                RAISE EXCEPTION 'space must have exactly its declared owner'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END $$
    """)
    op.execute("""CREATE CONSTRAINT TRIGGER space_owner_required AFTER INSERT OR UPDATE ON spaces
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION assert_space_owner()""")
    op.execute("""CREATE CONSTRAINT TRIGGER member_owner_required AFTER INSERT OR UPDATE OR DELETE
        ON space_members DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION assert_space_owner()""")


def downgrade() -> None:
    op.execute("DROP TRIGGER member_owner_required ON space_members")
    op.execute("DROP TRIGGER space_owner_required ON spaces")
    op.execute("DROP FUNCTION assert_space_owner()")
    for table in (
        "idempotency_records",
        "audit_logs",
        "space_members",
        "spaces",
        "auth_sessions",
        "users",
    ):
        op.drop_table(table)
