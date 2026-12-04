# always-on-agent

## Setup

1. Install dependencies (requires [uv](https://docs.astral.sh/uv/)):

   ```sh
   uv sync
   ```

2. Create your local env file and fill in the keys you have:

   ```sh
   cp .env.example .env
   ```

   Any key left empty is treated as unset. `DAILY_BUDGET_USD` defaults to `5.0`.

3. Verify your keys. This calls only the free "list models" endpoints, so it costs no tokens:

   ```sh
   uv run python scripts/check_keys.py
   ```

   Each provider with a key set reports OK/FAIL, latency, model count, and model IDs. The script exits with status 1 if any check fails.

   OpenRouter's model list is public and accepts any key, so the script first calls OpenRouter's free `GET /api/v1/key` endpoint to confirm the key is valid. It then prints the tier, usage, and limit. It never prints the key or the key's `label` field, which contains part of the key.

## Run the agent

```sh
uv run agent run "create hello.py that prints hello, then run it"
```

`uv run python -m agent.cli "<task>"` still works; a bare task means `run`.

- The agent works in `./workspace`. File tools can't leave that folder, but shell commands are not isolated, so the CLI asks `y/N` before each command. Pass `--no-approval` to skip the prompts.
- `--max-steps N` caps the number of model calls (default 20).
- The model comes from `AGENT_MODEL` (default `claude-sonnet-5-5`).
- Each run writes one JSON line per step to `runs/<run_id>.jsonl`.

## Event-driven mode (PostgreSQL)

All state lives in PostgreSQL, so the worker can exit between events. One event is one agent turn on a thread.

Set `DATABASE_URL` (default `postgresql:///always_on_agent`). The schema in `agent/schema.sql` is applied automatically by every command.

```sh
uv run agent enqueue --thread demo "create hello.py that prints hello"
uv run agent worker --once            # process one event, then exit
uv run agent worker --loop            # wait for events forever
uv run agent show --thread demo       # history, events, and action log
```

- `enqueue` inserts the event and sends `NOTIFY new_event` in the same transaction. `worker --loop` listens on that channel, falls back to polling every 30s, and logs which one woke it.
- Each claim takes a lease (`--lease`, default 600s), renewed before every model call and tool call. If a worker dies, another worker re-claims the event once the lease expires. After 3 attempts the event is marked `failed`.
- Events on one thread run one at a time, in order: an event waits while an earlier event on its thread is `pending` or `running`. A `failed` event no longer blocks later events on its thread, so they run without that turn in their history.
- A turn's messages are written in one transaction when the turn succeeds, together with marking the event `done`. A failed or crashed attempt leaves no messages, so a retry starts from a clean history.
- Every tool call gets an `action_log` row with `status='intent'` before it runs and `done`/`failed` after. Rows are never deleted; they are the audit trail, including for failed attempts. `exec_ms` is execution time only; `wall_ms` includes any approval wait.
- Every model call, including the final `end_turn` call, gets one `llm_calls` row with its token counts and latency. The row is committed right after the call returns, so failed attempts still show their cost. Join it to `action_log` on `(event_id, step_no)`. `agent show` prints model calls per event with per-event and per-thread token totals.
- All current tools act only on the sandbox (`kind='env'`), so a retry simply runs them again. Once `external` tools exist, a retry must first reconcile `intent` rows without a matching `done` (did the side effect happen?) instead of replaying them.
## Tests

```sh
uv run pytest
```

The tests use a scripted fake model, so they make no API calls. The database tests use `TEST_DATABASE_URL` (default `postgresql:///always_on_agent_test`) and truncate all tables before each test, so never point it at a database you care about.
