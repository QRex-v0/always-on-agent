# Always-on log

Goal: the agent acts without being asked (schedules, external triggers) and reaches the user on Telegram.
Times are local (PST). Newest phase last.

## Phase 0: exploration (16:24)

- Read the worker, loop, db, budget, web app, CLI. Every tool today is a sandbox tool (`kind='env'`), and the
  observer writes `action_log` rows keyed `{event}:{step}:{tool_use_id}`. The `tool_use_id` changes when a retry
  calls the model again, so that key cannot stop a notification from being sent twice.
- Plan:
  - Host tools (run by the worker, not the sandbox): `notify`, `fetch`, `schedule_create/list/delete`.
    `loop.run` takes them as an extra list; `agent run` (no database) does not get them.
  - `notify` is `kind='external'`, keyed `notify:{event}:{n}` (the n-th notify of the turn). A retry that
    reaches the same n finds the earlier row and does not send again.
  - Telegram: `agent telegram run` long-polls `getUpdates`; offset kept in PostgreSQL and advanced in the same
    transaction that enqueues the event. Replies go through a `telegram_outbox` row written in the same
    transaction that completes the turn, then sent at most once.
  - Scheduler: a thread in every worker process; `schedules ... FOR UPDATE SKIP LOCKED` plus a unique
    `(schedule_id, due_at)` row in `schedule_runs`.
  - `fetch`: stdlib `http.client`, resolve then connect to the checked IP (no second DNS lookup), manual redirects.
- `ALLOWED_EMAILS` is empty in `.env` (checked by count only), so the demo runs on the dev database
  (`agent dev`, user `dev@localhost`), where the web Activity view can be opened too.

## Phase 1: Telegram channel + host-tool plumbing (16:24-16:33)

- `agent/telegram.py`: `TelegramClient` (stdlib urllib; the token is in every URL, so errors never include it),
  link codes (8 chars, 10 min, only the sha256 is stored), `handle_update`, `poll_once`, `run_poller`
  (session advisory lock: one poller per database), and the outbox sender.
- Only private chats that are linked are served. Unlinked chats, groups, and non-message updates are dropped
  with no reply, and the offset still moves past them.
- Telegram messages go through the same per-user rate limit and budget check as the web app. Over budget, the
  user gets the reason and no turn runs.
- Outbox: the answer row is inserted inside `complete_event`'s transaction (new `also=` hook), so it exists
  exactly when the turn is done. Sending marks the row `sending` first. A row stuck in `sending` for 2 min becomes
  `unknown` and is not resent (at most once). Network failures go back to `pending` with a growing wait
  (30 s x attempts, 10 attempts).
- Stuck: the first version retried a failed send three times inside one `deliver_pending` call, so a single
  outage used up every attempt in milliseconds. A test caught it; fixed with the wait above.
- `loop.HostTool` + `loop.run(host_tools=...)`; `agent run` passes none, so the CLI tool set is unchanged.
- CLI: `agent telegram link [--user EMAIL] [--dev]`, `agent telegram run [--dev]`; `agent dev` also starts the
  poller when `TELEGRAM_BOT_TOKEN` is set, and sets `AGENT_DEV_MODE=1` for its children.

## Phase 2: notify (16:33-16:36)

- `kind='external'`, idempotency key `notify:{event_id}:{n}` (n-th notify of the turn). `db.log_external_intent`:
  - key free: this call sends;
  - key held by a `done` or `intent` row: the call gets its own row with no key and does not send ("already done"
    or "may or may not have happened; not repeated");
  - key held by a `failed` row: the key moves to the new row, which sends.
- Rate limit: at most `NOTIFY_PER_HOUR` (10) per user across all their conversations. The count and the send run
  under a per-user advisory lock, and the row is marked `done` inside that lock.
- Tests: `tests/test_telegram.py` (7), `tests/test_notify.py` (5). Full suite without Firecracker: 151 passed.
