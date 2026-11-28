"""Store immutable document versions and guarded document pointers."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004_document_versions"
down_revision: str | None = "0003_manual_issues"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "documents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("space_id", sa.Uuid(), sa.ForeignKey("spaces.id"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("current_version_id", sa.Uuid(), nullable=True),
        sa.Column("requested_version_id", sa.Uuid(), nullable=True),
        sa.Column("next_version_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("metadata", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("id", "space_id", name="uq_documents_id_space"),
        sa.CheckConstraint("revision > 0 AND next_version_no > 0", name="ck_document_counters"),
    )
    op.create_index("ix_documents_space_created", "documents", ["space_id", "created_at", "id"])
    op.create_table(
        "document_versions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("document_id", sa.Uuid(), sa.ForeignKey("documents.id"), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("filename", sa.String(200), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("object_key", sa.String(200), nullable=False, unique=True),
        sa.Column("mime", sa.String(40), nullable=False),
        sa.Column("applicable_versions", postgresql.JSONB(), nullable=False),
        sa.Column("index_status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("warnings", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("parser_version", sa.String(100), nullable=False),
        sa.Column("chunker_version", sa.String(100), nullable=False),
        sa.Column("embedding_profile", sa.String(200), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("document_id", "version_no", name="uq_document_version_no"),
        sa.UniqueConstraint("document_id", "id", name="uq_document_version_identity"),
        sa.CheckConstraint("version_no > 0 AND size_bytes > 0", name="ck_document_version_size"),
        sa.CheckConstraint(
            "index_status IN ('pending','parsing','embedding','ready','failed','discarded')",
            name="ck_document_index_status",
        ),
    )
    op.create_index(
        "ix_document_versions_document", "document_versions", ["document_id", "version_no"]
    )
    for pointer in ("current", "requested"):
        op.create_foreign_key(
            f"fk_document_{pointer}_version",
            "documents",
            "document_versions",
            ["id", f"{pointer}_version_id"],
            ["document_id", "id"],
            deferrable=True,
            initially="DEFERRED",
        )
    op.execute("""
        CREATE FUNCTION protect_document_source() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF ROW(NEW.id,NEW.document_id,NEW.version_no,NEW.filename,NEW.size_bytes,NEW.sha256,
                   NEW.object_key,NEW.mime,NEW.applicable_versions,NEW.parser_version,
                   NEW.chunker_version,NEW.embedding_profile,NEW.created_at)
               IS DISTINCT FROM
               ROW(OLD.id,OLD.document_id,OLD.version_no,OLD.filename,OLD.size_bytes,OLD.sha256,
                   OLD.object_key,OLD.mime,OLD.applicable_versions,OLD.parser_version,
                   OLD.chunker_version,OLD.embedding_profile,OLD.created_at) THEN
                RAISE EXCEPTION 'document version source is immutable' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute(
        "CREATE TRIGGER document_source_immutable BEFORE UPDATE ON document_versions "
        "FOR EACH ROW EXECUTE FUNCTION protect_document_source()"
    )
    op.execute("""
        CREATE FUNCTION validate_document_pointer() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE did uuid; current_id uuid; requested_id uuid; deleted timestamptz;
        BEGIN
            IF TG_TABLE_NAME='documents' THEN did:=COALESCE(NEW.id,OLD.id);
            ELSE did:=COALESCE(NEW.document_id,OLD.document_id); END IF;
            SELECT current_version_id,requested_version_id,deleted_at
                INTO current_id,requested_id,deleted FROM documents WHERE id=did;
            IF NOT FOUND THEN RETURN NULL; END IF;
            IF deleted IS NOT NULL AND (current_id IS NOT NULL OR requested_id IS NOT NULL) THEN
                RAISE EXCEPTION 'deleted document has active pointers' USING ERRCODE='23514';
            END IF;
            IF current_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM document_versions WHERE id=current_id AND document_id=did
                AND index_status='ready'
            ) THEN
                RAISE EXCEPTION 'current document version must be ready' USING ERRCODE='23514';
            END IF;
            RETURN NULL;
        END $$
    """)
    op.execute(
        "CREATE CONSTRAINT TRIGGER document_pointer_valid AFTER INSERT OR UPDATE ON documents "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION validate_document_pointer()"
    )
    op.execute(
        "CREATE CONSTRAINT TRIGGER version_pointer_valid AFTER INSERT OR UPDATE OR DELETE ON document_versions "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION validate_document_pointer()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER version_pointer_valid ON document_versions")
    op.execute("DROP TRIGGER document_pointer_valid ON documents")
    op.execute("DROP TRIGGER document_source_immutable ON document_versions")
    op.execute("DROP FUNCTION validate_document_pointer()")
    op.execute("DROP FUNCTION protect_document_source()")
    for pointer in ("current", "requested"):
        op.drop_constraint(f"fk_document_{pointer}_version", "documents", type_="foreignkey")
    op.drop_table("document_versions")
    op.drop_table("documents")
