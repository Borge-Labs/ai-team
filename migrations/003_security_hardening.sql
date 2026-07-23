CREATE TABLE IF NOT EXISTS slack_interactions (
    interaction_id text PRIMARY KEY,
    received_at timestamptz NOT NULL DEFAULT now(),
    payload jsonb NOT NULL
);
