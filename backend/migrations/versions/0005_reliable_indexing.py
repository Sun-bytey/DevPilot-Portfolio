"""Reliable indexing jobs, outbox, vector chunks and model-call ledger.

Downgrade is refused after chunks exist; restore/rebuild is then required.
"""

import sqlalchemy as sa
from alembic import op

revision = "0005_reliable_indexing"
down_revision = "0004_document_versions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE UNIQUE INDEX uq_documents_seed_key ON documents "
        "(space_id, (metadata ->> 'seed_key')) "
        "WHERE metadata ->> 'seed_key' IS NOT NULL"
    )
    op.execute("""
CREATE TABLE jobs (
        id UUID NOT NULL,
        space_id UUID NOT NULL,
        kind VARCHAR(40) DEFAULT 'document_index' NOT NULL,
        resource_id UUID NOT NULL,
        dispatch_generation INTEGER DEFAULT '1' NOT NULL,
        execution_generation INTEGER DEFAULT '0' NOT NULL,
        status VARCHAR(20) DEFAULT 'pending' NOT NULL,
        attempts INTEGER DEFAULT '0' NOT NULL,
        recoveries INTEGER DEFAULT '0' NOT NULL,
        total_chunks INTEGER DEFAULT '0' NOT NULL,
        completed_chunks INTEGER DEFAULT '0' NOT NULL,
        dispatched_at TIMESTAMP WITH TIME ZONE,
        next_attempt_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        heartbeat_at TIMESTAMP WITH TIME ZONE,
        worker_identity VARCHAR(200),
        last_error VARCHAR(100),
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT uq_job_resource UNIQUE (kind, resource_id),
        CONSTRAINT ck_job_status CHECK (status IN (
            'pending','dispatched','running','waiting','succeeded','failed','cancelled')),
        CONSTRAINT ck_job_generations CHECK (
            dispatch_generation > 0 AND execution_generation >= 0
            AND attempts >= 0 AND recoveries >= 0),
        CONSTRAINT ck_job_progress CHECK (
            completed_chunks >= 0 AND total_chunks >= completed_chunks),
        FOREIGN KEY(space_id) REFERENCES spaces (id)
)
    """)
    op.execute("""
CREATE INDEX ix_jobs_schedule ON jobs (status, next_attempt_at)
    """)
    op.execute("""
CREATE TABLE job_outbox (
        id UUID NOT NULL,
        job_id UUID NOT NULL,
        generation INTEGER NOT NULL,
        available_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        published_at TIMESTAMP WITH TIME ZONE,
        lease_until TIMESTAMP WITH TIME ZONE,
        attempts INTEGER DEFAULT '0' NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT uq_outbox_generation UNIQUE (job_id, generation),
        FOREIGN KEY(job_id) REFERENCES jobs (id)
)
    """)
    op.execute("""
CREATE INDEX ix_outbox_schedule ON job_outbox (published_at, available_at)
    """)
    op.execute("""
CREATE TABLE chunks (
        id UUID NOT NULL,
        space_id UUID NOT NULL,
        version_id UUID NOT NULL,
        ordinal INTEGER NOT NULL,
        text TEXT NOT NULL,
        text_hash VARCHAR(64) NOT NULL,
        heading_path JSONB NOT NULL,
        locator JSONB NOT NULL,
        source_spans JSONB NOT NULL,
        applicable_versions JSONB NOT NULL,
        tokens INTEGER NOT NULL,
        tokens_json JSONB,
        language VARCHAR(64),
        continued_from INTEGER,
        parser_version VARCHAR(100) NOT NULL,
        chunker_version VARCHAR(100) NOT NULL,
        embedding_profile VARCHAR(200) NOT NULL,
        embedding public.VECTOR(512) NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT uq_chunk_ordinal UNIQUE (version_id, ordinal),
        CONSTRAINT ck_chunk_tokens CHECK (ordinal >= 0 AND tokens > 0 AND tokens <= 510),
        FOREIGN KEY(space_id) REFERENCES spaces (id),
        FOREIGN KEY(version_id) REFERENCES document_versions (id)
)
    """)
    op.execute("""
CREATE INDEX ix_chunks_space_version ON chunks (space_id, version_id)
    """)
    op.execute("""
CREATE TABLE model_calls (
        id UUID NOT NULL,
        job_id UUID NOT NULL,
        purpose VARCHAR(40) NOT NULL,
        model VARCHAR(200) NOT NULL,
        embedding_profile VARCHAR(200) NOT NULL,
        request_hash VARCHAR(64) NOT NULL,
        status VARCHAR(20) NOT NULL,
        usage JSONB NOT NULL,
        duration_ms FLOAT,
        cost_estimate FLOAT,
        error_code VARCHAR(100),
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        PRIMARY KEY (id),
        FOREIGN KEY(job_id) REFERENCES jobs (id)
)
    """)
    op.execute("""
CREATE INDEX ix_model_calls_job_id ON model_calls (job_id)
    """)
    op.execute("""
        INSERT INTO jobs (id,space_id,kind,resource_id)
        SELECT gen_random_uuid(),d.space_id,'document_index',v.id
        FROM document_versions v JOIN documents d ON d.id=v.document_id
        WHERE d.deleted_at IS NULL AND v.index_status IN ('pending','parsing','embedding')
    """)
    op.execute("""
        INSERT INTO job_outbox (id,job_id,generation)
        SELECT gen_random_uuid(),id,dispatch_generation FROM jobs
    """)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM chunks")):
        raise RuntimeError("Indexed chunks exist; downgrade requires a backup/rebuild plan")
    for table in ("model_calls", "chunks", "job_outbox", "jobs"):
        op.drop_table(table)
    op.drop_index("uq_documents_seed_key", table_name="documents")
