"""Persistent private RAG runs, messages, evidence and model-call association.

Revision ID: 0006_persistent_rag
Revises: 0005_reliable_indexing
"""

import sqlalchemy as sa
from alembic import op

revision = "0006_persistent_rag"
down_revision = "0005_reliable_indexing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE conversations (
	id UUID NOT NULL,
	space_id UUID NOT NULL,
	owner_id UUID NOT NULL,
	title VARCHAR(120) NOT NULL,
	revision INTEGER DEFAULT '1' NOT NULL,
	context_revision INTEGER DEFAULT '1' NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (space_id, id, owner_id),
	FOREIGN KEY(space_id) REFERENCES spaces (id),
	FOREIGN KEY(owner_id) REFERENCES users (id)
)
    """)
    op.execute("""
CREATE INDEX ix_conversations_owner_id ON conversations (owner_id)
    """)
    op.execute("""
CREATE INDEX ix_conversations_space_id ON conversations (space_id)
    """)
    op.execute("""
CREATE TABLE runs (
	id UUID NOT NULL,
	space_id UUID NOT NULL,
	owner_id UUID NOT NULL,
	conversation_id UUID NOT NULL,
	status VARCHAR(30) DEFAULT 'queued' NOT NULL,
	revision INTEGER DEFAULT '1' NOT NULL,
	last_seq INTEGER DEFAULT '0' NOT NULL,
	input TEXT NOT NULL,
	input_hash VARCHAR(64) NOT NULL,
	config_snapshot JSONB NOT NULL,
	corpus_manifest JSONB NOT NULL,
	graph_thread_id UUID NOT NULL,
	execution_generation INTEGER DEFAULT '0' NOT NULL,
	attempts INTEGER DEFAULT '0' NOT NULL,
	result JSONB,
	error VARCHAR(100),
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	finished_at TIMESTAMP WITH TIME ZONE,
	PRIMARY KEY (id),
	FOREIGN KEY(space_id, conversation_id, owner_id) REFERENCES conversations (space_id, id, owner_id),
	UNIQUE (id, conversation_id),
	CONSTRAINT ck_run_status CHECK (status IN ('queued','running','waiting_approval','cancelling','succeeded','failed','cancelled')),
	CONSTRAINT ck_run_counters CHECK (revision > 0 AND last_seq >= 0 AND execution_generation >= 0 AND attempts >= 0),
	FOREIGN KEY(space_id) REFERENCES spaces (id),
	FOREIGN KEY(owner_id) REFERENCES users (id),
	UNIQUE (graph_thread_id)
)
    """)
    op.execute("""
CREATE INDEX ix_runs_owner_space_created ON runs (owner_id, space_id, created_at, id)
    """)
    op.execute("""
CREATE UNIQUE INDEX uq_conversation_active_run ON runs (conversation_id) WHERE status IN ('queued','running','waiting_approval','cancelling')
    """)
    op.execute("""
CREATE TABLE messages (
	id UUID NOT NULL,
	conversation_id UUID NOT NULL,
	run_id UUID NOT NULL,
	role VARCHAR(20) NOT NULL,
	content TEXT NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(run_id, conversation_id) REFERENCES runs (id, conversation_id),
	UNIQUE (run_id, role),
	CONSTRAINT ck_message_role CHECK (role IN ('user','assistant')),
	FOREIGN KEY(conversation_id) REFERENCES conversations (id)
)
    """)
    op.execute("""
CREATE INDEX ix_messages_conversation_id ON messages (conversation_id)
    """)
    op.execute("""
CREATE TABLE run_events (
	run_id UUID NOT NULL,
	seq INTEGER NOT NULL,
	type VARCHAR(80) NOT NULL,
	payload JSONB NOT NULL,
	event_key VARCHAR(150) NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (run_id, seq),
	UNIQUE (run_id, event_key),
	FOREIGN KEY(run_id) REFERENCES runs (id)
)
    """)
    op.execute("""
CREATE TABLE evidence (
	id UUID NOT NULL,
	run_id UUID NOT NULL,
	label VARCHAR(10) NOT NULL,
	kind VARCHAR(30) NOT NULL,
	source_id UUID NOT NULL,
	version_id UUID NOT NULL,
	source_revision INTEGER NOT NULL,
	locator JSONB NOT NULL,
	excerpt TEXT NOT NULL,
	content_hash VARCHAR(64) NOT NULL,
	observed_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (run_id, label),
	FOREIGN KEY(run_id) REFERENCES runs (id),
	FOREIGN KEY(source_id) REFERENCES chunks (id),
	FOREIGN KEY(version_id) REFERENCES document_versions (id)
)
    """)
    op.execute("""
CREATE INDEX ix_evidence_run_id ON evidence (run_id)
    """)
    op.execute("""
ALTER TABLE chunks ADD COLUMN tokenizer_version VARCHAR(100)
    """)
    op.execute("""
ALTER TABLE model_calls ALTER COLUMN job_id DROP NOT NULL
    """)
    op.execute("""
ALTER TABLE model_calls ADD COLUMN run_id UUID REFERENCES runs(id)
    """)
    op.execute("""
ALTER TABLE model_calls ADD COLUMN prompt_version VARCHAR(100)
    """)
    op.execute("""
ALTER TABLE model_calls ADD COLUMN attempts JSONB
    """)
    op.execute("""
CREATE INDEX ix_model_calls_run_id ON model_calls (run_id)
    """)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM conversations")):
        raise RuntimeError("Conversation data exists; downgrade requires a backup plan")
    op.drop_index("ix_model_calls_run_id", table_name="model_calls")
    for column in ("run_id", "prompt_version", "attempts"):
        op.drop_column("model_calls", column)
    op.execute("ALTER TABLE model_calls ALTER COLUMN job_id SET NOT NULL")
    op.drop_column("chunks", "tokenizer_version")
    op.drop_table("evidence")
    op.drop_table("run_events")
    op.drop_table("messages")
    op.drop_table("runs")
    op.drop_table("conversations")
