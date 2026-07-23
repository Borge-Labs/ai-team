CREATE TABLE IF NOT EXISTS automations (
    id uuid PRIMARY KEY,
    title text NOT NULL,
    description text NOT NULL DEFAULT '',
    task_prompt text NOT NULL,
    kind text NOT NULL DEFAULT 'scheduled_task',
    status text NOT NULL DEFAULT 'pending',
    schedule_kind text NOT NULL,
    interval_minutes integer,
    time_of_day text,
    timezone text NOT NULL DEFAULT 'UTC',
    action_policy text NOT NULL DEFAULT 'notify_only',
    post_policy text NOT NULL DEFAULT 'always',
    owner_persona_id text,
    channel_id text NOT NULL,
    thread_ts text,
    created_by text,
    source_message_ts text,
    next_run_at timestamptz,
    last_run_at timestamptz,
    last_result_hash text,
    last_observed_hash text,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS automations_due_idx
    ON automations (status, next_run_at)
    WHERE status = 'active';

CREATE INDEX IF NOT EXISTS automations_channel_thread_idx
    ON automations (channel_id, (COALESCE(thread_ts, source_message_ts)), status);

CREATE TABLE IF NOT EXISTS automation_runs (
    id uuid PRIMARY KEY,
    automation_id uuid NOT NULL REFERENCES automations(id) ON DELETE CASCADE,
    status text NOT NULL,
    due_at timestamptz,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    result_hash text,
    observed_hash text,
    posted_message_ts text,
    error text,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS automation_runs_automation_idx
    ON automation_runs (automation_id, started_at DESC);
