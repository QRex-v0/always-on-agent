-- Current schema, applied idempotently at startup by agent.db.apply_schema.

CREATE TABLE IF NOT EXISTS events (
    id                BIGSERIAL PRIMARY KEY,
    conversation_id   TEXT NOT NULL,
    payload           TEXT NOT NULL,
    status            TEXT NOT NULL CHECK (status IN ('pending', 'running', 'done', 'failed')),
    lease_until       TIMESTAMPTZ,
    attempts          INT NOT NULL DEFAULT 0,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_at        TIMESTAMPTZ,  -- latest claim; claimed_at - created_at is wake-up latency
    finished_at       TIMESTAMPTZ,
    error             TEXT,
    sandbox_wake_ms   INT,
    sandbox_wake_kind TEXT          -- created | started | unpaused | already_running; firecracker: restored | booted
);

-- Keeps claiming fast as done rows pile up.
CREATE INDEX IF NOT EXISTS events_open_idx ON events (id) WHERE status IN ('pending', 'running');
-- Serves the "earlier open event on the same conversation" check in claim_event.
CREATE INDEX IF NOT EXISTS events_open_conversation_idx ON events (conversation_id, id) WHERE status IN ('pending', 'running');

CREATE TABLE IF NOT EXISTS messages (
    id              BIGSERIAL PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    seq             INT NOT NULL,
    role            TEXT NOT NULL,
    content         JSONB NOT NULL,
    event_id        BIGINT REFERENCES events(id),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (conversation_id, seq)
);

-- One row per tool call: 'intent' before it runs, 'done'/'failed' after. Join to llm_calls on (event_id, step_no).
CREATE TABLE IF NOT EXISTS action_log (
    id           BIGSERIAL PRIMARY KEY,
    event_id     BIGINT REFERENCES events(id),
    step_no      INT,
    kind         TEXT CHECK (kind IN ('env', 'external')),
    tool         TEXT,
    args         JSONB,
    model_output JSONB,
    status       TEXT CHECK (status IN ('intent', 'done', 'failed')),
    result       TEXT,
    idem_key     TEXT UNIQUE,
    exec_ms      INT,
    wall_ms      INT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS action_log_event_idx ON action_log (event_id);

-- One row per model call, including the final end_turn call.
CREATE TABLE IF NOT EXISTS llm_calls (
    id                          BIGSERIAL PRIMARY KEY,
    event_id                    BIGINT REFERENCES events(id),
    step_no                     INT,
    model                       TEXT,
    stop_reason                 TEXT,
    input_tokens                INT,
    output_tokens               INT,
    cache_creation_input_tokens INT,
    cache_read_input_tokens     INT,
    latency_ms                  INT,
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS llm_calls_event_idx ON llm_calls (event_id);

-- Web app conversations. CLI conversations (agent enqueue) have no row here.
CREATE TABLE IF NOT EXISTS conversations (
    id               TEXT PRIMARY KEY,
    owner_email      TEXT NOT NULL,
    title            TEXT NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_activity_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    sandbox_state    TEXT NOT NULL DEFAULT 'asleep' CHECK (sandbox_state IN ('awake', 'asleep'))
);

CREATE INDEX IF NOT EXISTS conversations_owner_idx ON conversations (owner_email, last_activity_at DESC);
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS sandbox_cleaned_at TIMESTAMPTZ;

-- Columns added after the first release. ADD COLUMN IF NOT EXISTS keeps this file idempotent.
-- attempt: the event attempt that wrote the row, so a view can show only the latest attempt.
ALTER TABLE llm_calls ADD COLUMN IF NOT EXISTS attempt INT;
ALTER TABLE llm_calls ADD COLUMN IF NOT EXISTS text TEXT;              -- the model's text output for this call
ALTER TABLE llm_calls ADD COLUMN IF NOT EXISTS cost_usd NUMERIC(12, 6); -- priced when written
ALTER TABLE llm_calls ADD COLUMN IF NOT EXISTS reserved BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE action_log ADD COLUMN IF NOT EXISTS attempt INT;
ALTER TABLE events ADD COLUMN IF NOT EXISTS stop_reason TEXT;          -- end_turn | max_steps | budget | ...

-- Daily budget sums.
CREATE INDEX IF NOT EXISTS llm_calls_created_idx ON llm_calls (created_at);
-- A conversation's events, and per-user rate limits.
CREATE INDEX IF NOT EXISTS events_conversation_idx ON events (conversation_id, id);
