-- Persona signals: a per-channel, per-teammate contribution score captured after
-- multi-person rounds, so the chair router can learn which teammates actually add
-- value on this channel's questions and cast better over time.

CREATE TABLE IF NOT EXISTS persona_signals (
    id uuid PRIMARY KEY,
    channel_id text NOT NULL,
    persona_id text NOT NULL,
    score smallint NOT NULL DEFAULT 0,
    source text NOT NULL DEFAULT 'assessment',
    message_ts text,
    note text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS persona_signals_channel_idx
    ON persona_signals (channel_id, created_at DESC);
