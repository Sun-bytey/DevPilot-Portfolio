"""Protect membership identity and append-only audit facts."""

from collections.abc import Sequence

from alembic import op

revision: str = "0002_identity_integrity"
down_revision: str | None = "0001_accounts_spaces"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION protect_membership_identity() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.space_id <> OLD.space_id OR NEW.user_id <> OLD.user_id THEN
                RAISE EXCEPTION 'membership identity is immutable' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""CREATE TRIGGER membership_identity_immutable BEFORE UPDATE ON space_members
        FOR EACH ROW EXECUTE FUNCTION protect_membership_identity()""")
    op.execute("""
        CREATE FUNCTION protect_audit_facts() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'audit facts are append-only' USING ERRCODE = '23514';
        END $$
    """)
    op.execute("""CREATE TRIGGER audit_facts_immutable BEFORE UPDATE OR DELETE ON audit_logs
        FOR EACH ROW EXECUTE FUNCTION protect_audit_facts()""")


def downgrade() -> None:
    op.execute("DROP TRIGGER audit_facts_immutable ON audit_logs")
    op.execute("DROP FUNCTION protect_audit_facts()")
    op.execute("DROP TRIGGER membership_identity_immutable ON space_members")
    op.execute("DROP FUNCTION protect_membership_identity()")
