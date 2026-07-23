CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS slack_events (
    event_id text PRIMARY KEY,
    received_at timestamptz NOT NULL DEFAULT now(),
    payload jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS slack_interactions (
    interaction_id text PRIMARY KEY,
    received_at timestamptz NOT NULL DEFAULT now(),
    payload jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS slack_messages (
    id bigserial PRIMARY KEY,
    channel_id text NOT NULL,
    thread_ts text,
    message_ts text NOT NULL,
    slack_user_id text,
    bot_id text,
    persona_id text,
    text text NOT NULL DEFAULT '',
    files jsonb NOT NULL DEFAULT '[]'::jsonb,
    raw_event jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (channel_id, message_ts)
);

CREATE TABLE IF NOT EXISTS agent_memories (
    id bigserial PRIMARY KEY,
    kind text NOT NULL,
    title text NOT NULL,
    body text NOT NULL,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS team_docs (
    doc_key text PRIMARY KEY,
    title text NOT NULL,
    body text NOT NULL,
    updated_by text NOT NULL DEFAULT 'system',
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS proposed_doc_updates (
    id uuid PRIMARY KEY,
    doc_key text NOT NULL,
    title text NOT NULL,
    proposed_body text NOT NULL,
    rationale text NOT NULL DEFAULT '',
    proposed_by text NOT NULL,
    status text NOT NULL DEFAULT 'pending',
    slack_channel_id text NOT NULL,
    slack_message_ts text,
    slack_thread_ts text,
    created_at timestamptz NOT NULL DEFAULT now(),
    decided_at timestamptz
);

CREATE TABLE IF NOT EXISTS repo_chunks (
    repo text NOT NULL,
    path text NOT NULL,
    commit_sha text NOT NULL,
    chunk_index integer NOT NULL,
    content text NOT NULL,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    embedding vector(768),
    search_tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', content)) STORED,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repo, path, commit_sha, chunk_index)
);

CREATE INDEX IF NOT EXISTS repo_chunks_search_idx ON repo_chunks USING gin (search_tsv);
CREATE INDEX IF NOT EXISTS repo_chunks_repo_path_idx ON repo_chunks (repo, path);
CREATE INDEX IF NOT EXISTS repo_chunks_embedding_idx ON repo_chunks USING hnsw (embedding vector_cosine_ops);

CREATE TABLE IF NOT EXISTS visual_artifacts (
    id uuid PRIMARY KEY,
    slack_file_id text,
    slack_channel_id text NOT NULL,
    slack_thread_ts text,
    gcs_uri text NOT NULL,
    mime_type text NOT NULL,
    source text NOT NULL,
    prompt text,
    model text,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS usage_events (
    id bigserial PRIMARY KEY,
    model text NOT NULL,
    persona_id text,
    input_tokens integer NOT NULL DEFAULT 0,
    output_tokens integer NOT NULL DEFAULT 0,
    estimated_cost_usd numeric(12, 6) NOT NULL DEFAULT 0,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS repo_ingestion_runs (
    id bigserial PRIMARY KEY,
    repo text NOT NULL,
    commit_sha text NOT NULL,
    status text NOT NULL,
    files_seen integer NOT NULL DEFAULT 0,
    chunks_written integer NOT NULL DEFAULT 0,
    error text,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz
);
