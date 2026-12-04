-- Applied idempotently at startup by agent.db.apply_schema.

-- Rename "thread" to "conversation" in databases created before the rename.
-- Runs first, so the statements below only ever see the new names.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = 'events' AND column_name = 'thread_id') THEN
        ALTER TABLE events RENAME COLUMN thread_id TO conversation_id;
    END IF;
    IF EXISTS (SELECT 1 FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = 'messages' AND column_name = 'thread_id') THEN
        ALTER TABLE messages RENAME COLUMN thread_id TO conversation_id;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_constraint
                WHERE conname = 'messages_thread_id_seq_key' AND connamespace = current_schema()::regnamespace) THEN
        -- Renames the constraint's index as well.
        ALTER TABLE messages RENAME CONSTRAINT messages_thread_id_seq_key TO messages_conversation_id_seq_key;
    END IF;
END $$;
ALTER INDEX IF EXISTS events_open_thread_idx RENAME TO events_open_conversation_idx;

CREATE TABLE IF NOT EXISTS events (
    id          BIGSERIAL PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    payload     TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('pending', 'running', 'done', 'failed')),
    lease_until TIMESTAMPTZ,
    attempts    INT NOT NULL DEFAULT 0,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    error       TEXT
);

-- Keeps claiming fast as done rows pile up.
CREATE INDEX IF NOT EXISTS events_open_idx ON events (id) WHERE status IN ('pending', 'running');
-- Serves the "earlier open event on the same conversation" check in claim_event.
CREATE INDEX IF NOT EXISTS events_open_conversation_idx ON events (conversation_id, id) WHERE status IN ('pending', 'running');

ALTER TABLE events
    ADD COLUMN IF NOT EXISTS claimed_at        TIMESTAMPTZ,  -- latest claim; claimed_at - created_at is wake-up latency
    ADD COLUMN IF NOT EXISTS sandbox_wake_ms   INT,
    ADD COLUMN IF NOT EXISTS sandbox_wake_kind TEXT;         -- created | started | unpaused | already_running

CREATE TABLE IF NOT EXISTS messages (
    id         BIGSERIAL PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    seq        INT NOT NULL,
    role       TEXT NOT NULL,
    content    JSONB NOT NULL,
    event_id   BIGINT REFERENCES events(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (conversation_id, seq)
);

CREATE TABLE IF NOT EXISTS action_log (
    id                          BIGSERIAL PRIMARY KEY,
    event_id                    BIGINT REFERENCES events(id),
    step_no                     INT,
    kind                        TEXT CHECK (kind IN ('env', 'external')),
    tool                        TEXT,
    args                        JSONB,
    model_output                JSONB,
    status                      TEXT CHECK (status IN ('intent', 'done', 'failed')),
    result                      TEXT,
    idem_key                    TEXT UNIQUE,
    exec_ms                     INT,
    wall_ms                     INT,
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Token and latency figures moved to llm_calls (one row per model call); a step
-- with several tool calls used to copy them onto every action_log row.
ALTER TABLE action_log
    DROP COLUMN IF EXISTS input_tokens,
    DROP COLUMN IF EXISTS output_tokens,
    DROP COLUMN IF EXISTS cache_creation_input_tokens,
    DROP COLUMN IF EXISTS cache_read_input_tokens,
    DROP COLUMN IF EXISTS latency_ms;

CREATE INDEX IF NOT EXISTS action_log_event_idx ON action_log (event_id);

-- One row per model call, including the final end_turn call. Join to action_log on (event_id, step_no).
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
