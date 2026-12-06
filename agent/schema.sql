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

-- Where an event came from: web | cli | telegram | schedule (NULL: written before this column).
ALTER TABLE events ADD COLUMN IF NOT EXISTS source TEXT;
-- Telegram chat that gets the turn's final answer (Telegram messages only; scheduled turns reach the user via notify).
ALTER TABLE events ADD COLUMN IF NOT EXISTS reply_chat_id BIGINT;
ALTER TABLE events ADD COLUMN IF NOT EXISTS schedule_id BIGINT;

-- Telegram. A one-time code printed by `agent telegram link` pairs a private chat with a user.
CREATE TABLE IF NOT EXISTS telegram_link_codes (
    code_hash   TEXT PRIMARY KEY,   -- sha256 of the code; the code itself is never stored
    owner_email TEXT NOT NULL,
    expires_at  TIMESTAMPTZ NOT NULL,
    used_at     TIMESTAMPTZ,
    chat_id     BIGINT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS telegram_chats (
    chat_id         BIGINT PRIMARY KEY,
    owner_email     TEXT NOT NULL,
    conversation_id TEXT NOT NULL,  -- the dedicated conversation that messages from this chat go to
    linked_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS telegram_chats_owner_idx ON telegram_chats (owner_email, linked_at DESC);

-- getUpdates offset: advanced in the same transaction that handles the update.
CREATE TABLE IF NOT EXISTS telegram_state (
    id            INT PRIMARY KEY CHECK (id = 1),
    update_offset BIGINT NOT NULL DEFAULT 0
);

-- Messages to send to Telegram. Sent at most once: a row left in 'sending' by a crash becomes 'unknown'.
CREATE TABLE IF NOT EXISTS telegram_outbox (
    id          BIGSERIAL PRIMARY KEY,
    chat_id     BIGINT NOT NULL,
    owner_email TEXT,
    kind        TEXT NOT NULL,      -- answer | error | link | budget | info
    text        TEXT NOT NULL,
    event_id    BIGINT REFERENCES events(id),
    idem_key    TEXT UNIQUE,
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'sending', 'sent', 'failed', 'unknown')),
    attempts    INT NOT NULL DEFAULT 0,
    error       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_at  TIMESTAMPTZ,
    sent_at     TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS telegram_outbox_open_idx ON telegram_outbox (id) WHERE status IN ('pending', 'sending');
CREATE INDEX IF NOT EXISTS telegram_outbox_owner_idx ON telegram_outbox (owner_email, id);

-- Schedules: exactly one of cron / interval_s is set.
CREATE TABLE IF NOT EXISTS schedules (
    id               BIGSERIAL PRIMARY KEY,
    owner_email      TEXT NOT NULL,
    conversation_id  TEXT NOT NULL,
    cron             TEXT,
    interval_s       INT,
    task             TEXT NOT NULL,
    next_due_at      TIMESTAMPTZ NOT NULL,
    created_by_event BIGINT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    deleted_at       TIMESTAMPTZ,
    CHECK ((cron IS NULL) <> (interval_s IS NULL))
);

CREATE INDEX IF NOT EXISTS schedules_due_idx ON schedules (next_due_at) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS schedules_owner_idx ON schedules (owner_email) WHERE deleted_at IS NULL;

-- One row per due time; the unique key is what makes a due time fire once across workers.
CREATE TABLE IF NOT EXISTS schedule_runs (
    id          BIGSERIAL PRIMARY KEY,
    schedule_id BIGINT NOT NULL REFERENCES schedules(id),
    due_at      TIMESTAMPTZ NOT NULL,
    event_id    BIGINT REFERENCES events(id),
    status      TEXT NOT NULL CHECK (status IN ('enqueued', 'skipped_budget', 'skipped_busy')),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (schedule_id, due_at)
);

-- "Over budget, scheduled runs skipped" is sent once per user per budget day.
CREATE TABLE IF NOT EXISTS budget_notices (
    owner_email TEXT NOT NULL,
    day         DATE NOT NULL,
    PRIMARY KEY (owner_email, day)
);

-- Activity view and the notify rate limit.
CREATE INDEX IF NOT EXISTS action_log_tool_idx ON action_log (tool, id) WHERE tool IN ('fetch', 'notify');

-- Turn taint: hosts whose fetch results entered this turn's context. Empty: the turn read no untrusted content.
ALTER TABLE events ADD COLUMN IF NOT EXISTS tainted_domains TEXT[] NOT NULL DEFAULT '{}';
-- Inline keyboard sent with the message (approval buttons).
ALTER TABLE telegram_outbox ADD COLUMN IF NOT EXISTS reply_markup JSONB;

-- Schedule changes asked for by the model. Nothing changes until the owner approves from the chat the
-- request was sent to; a request not answered by expires_at is rejected.
CREATE TABLE IF NOT EXISTS schedule_requests (
    id              BIGSERIAL PRIMARY KEY,
    owner_email     TEXT NOT NULL,
    action          TEXT NOT NULL CHECK (action IN ('create', 'delete')),
    task            TEXT,
    cron            TEXT,
    interval_s      INT,
    conversation_id TEXT,           -- create: where runs go (NULL: a new conversation, made on approval)
    schedule_id     BIGINT,         -- delete: the target; create: the schedule made on approval
    event_id        BIGINT REFERENCES events(id),
    tainted_domains TEXT[] NOT NULL DEFAULT '{}',
    chat_id         BIGINT NOT NULL,  -- the only chat whose answer counts
    token           TEXT NOT NULL,    -- part of the button data
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'approved', 'rejected', 'expired', 'failed')),
    result          TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at      TIMESTAMPTZ NOT NULL,
    decided_at      TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS schedule_requests_pending_idx ON schedule_requests (owner_email) WHERE status = 'pending';

-- Delivery policy of each outbox row (agent.delivery), fixed when the row is queued.
ALTER TABLE telegram_outbox ADD COLUMN IF NOT EXISTS policy TEXT NOT NULL DEFAULT 'at_most_once';
ALTER TABLE telegram_outbox ADD COLUMN IF NOT EXISTS ambiguous_retries INT NOT NULL DEFAULT 0;
-- The owner's answer for an 'unknown' row: delivered | not_delivered.
ALTER TABLE telegram_outbox ADD COLUMN IF NOT EXISTS resolution TEXT;
ALTER TABLE telegram_outbox ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS telegram_outbox_unknown_idx ON telegram_outbox (owner_email) WHERE status = 'unknown';
CREATE INDEX IF NOT EXISTS telegram_outbox_kind_idx ON telegram_outbox (owner_email, kind, created_at);

-- Wrong link codes sent by unlinked chats; after LINK_GUESSES_PER_HOUR in an hour, a chat's codes are not checked.
CREATE TABLE IF NOT EXISTS telegram_link_failures (
    id         BIGSERIAL PRIMARY KEY,
    chat_id    BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS telegram_link_failures_chat_idx ON telegram_link_failures (chat_id, created_at);
