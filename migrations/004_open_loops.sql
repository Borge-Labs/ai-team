-- Open loops: durable commitments, decisions, next steps and open questions the
-- team is on the hook for, so it can follow up across summons instead of forgetting.

CREATE TABLE IF NOT EXISTS open_loops (
    id uuid PRIMARY KEY,
    channel_id text NOT NULL,
    thread_ts text,
    summary text NOT NULL,
    kind text NOT NULL DEFAULT 'commitment',
    owner text,
    status text NOT NULL DEFAULT 'open',
    due_label text,
    source_message_ts text,
    closed_reason text,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS open_loops_channel_status_idx
    ON open_loops (channel_id, status, created_at DESC);
