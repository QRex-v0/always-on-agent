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

- With the default local sandbox, the agent works in `./workspace`. File tools can't leave that folder, but shell commands are not isolated, so the CLI asks `y/N` before each command. Pass `--no-approval` to skip the prompts, or `--sandbox docker` to run commands in a container (see below).
- Tools: `bash`, `read_file`, `edit_file` (replace one exact occurrence of a string; fails if it is missing or appears more than once), and `write_file` (new files or full rewrites).
- The system prompt starts with a short Environment block: OS, architecture, Python version, sed flavor, whether git/curl/node are installed, network on/off, and the working directory. The Docker sandbox fills it from a probe run when the container is created and stores the result in `data/sandbox_env/<conversation_id>.txt`, outside the workspace.
- `--max-steps N` caps the number of model calls (default 20).
- The model comes from `AGENT_MODEL` (default `claude-sonnet-5-5`).
- Each run writes one JSON line per step to `runs/<run_id>.jsonl`.

## Event-driven mode (PostgreSQL)

All state lives in PostgreSQL, so the worker can exit between events. One event is one agent turn on a conversation.

Set `DATABASE_URL` (default `postgresql:///always_on_agent`). The schema in `agent/schema.sql` is applied automatically by every command.

```sh
uv run agent enqueue --conversation demo "create hello.py that prints hello"
uv run agent worker --once            # process one event, then exit
uv run agent worker --loop            # wait for events forever
uv run agent show --conversation demo       # history, events, and action log
```

- `enqueue` inserts the event and sends `NOTIFY new_event` in the same transaction. `worker --loop` listens on that channel, falls back to polling every 30s, and logs which one woke it.
- Each claim takes a lease (`--lease`, default 600s), renewed before every model call and tool call. If a worker dies, another worker re-claims the event once the lease expires. After 3 attempts the event is marked `failed`.
- Events on one conversation run one at a time, in order: an event waits while an earlier event on its conversation is `pending` or `running`. A `failed` event no longer blocks later events on its conversation, so they run without that turn in their history.
- A turn's messages are written in one transaction when the turn succeeds, together with marking the event `done`. A failed or crashed attempt leaves no messages, so a retry starts from a clean history.
- Every tool call gets an `action_log` row with `status='intent'` before it runs and `done`/`failed` after. Rows are never deleted; they are the audit trail, including for failed attempts. `exec_ms` is execution time only; `wall_ms` includes any approval wait.
- Every model call, including the final `end_turn` call, gets one `llm_calls` row with its token counts and latency. The row is committed right after the call returns, so failed attempts still show their cost. Join it to `action_log` on `(event_id, step_no)`. `agent show` prints model calls per event with per-event and per-conversation token totals.
- All current tools act only on the sandbox (`kind='env'`), so a retry simply runs them again. Once `external` tools exist, a retry must first reconcile `intent` rows without a matching `done` (did the side effect happen?) instead of replaying them.
- `agent show` also prints, per event, the enqueue-to-claim latency (`claimed_at - created_at`; `claimed_at` is the latest claim, so it includes earlier attempts for a retried event) and how long the sandbox took to wake.

## Docker sandbox

`worker` uses `--sandbox docker` by default; `run` uses `--sandbox local` (pass `--sandbox docker` to use a container named after `--conversation`, default `run`). Each conversation gets its own long-lived container, which sleeps between turns.

- Container `aoa-<conversation_id>`, image `SANDBOX_IMAGE` (default `python:3.12-slim`), running `sleep infinity` under `--init`. Conversation IDs with characters outside `[A-Za-z0-9_.-]` are rewritten and get a hash suffix.
- The conversation's workspace `data/workspaces/<conversation_id>/` is bind-mounted at `/workspace`, the working directory. File tools read and write the host directory with the same path confinement as the local sandbox.
- Limits: `--network none` (override with `SANDBOX_NETWORK`), `--memory 1g`, `--cpus 1`, `--pids-limit 256`. No host environment variables are passed in, and each command runs under `env -i` with only `PATH`, `LANG`, and `HOME`, so variables the image sets (such as `GPG_KEY`) are hidden too.
- Commands run as `docker exec <name> timeout -s KILL <timeout_s> sh -c <cmd>`. Killing the host-side `docker exec` client does not stop the process inside the container, so the in-container `timeout` enforces the limit (it kills the command's whole process group). A host-side timeout of `timeout_s + 5` is the backstop.
- The container is the safety boundary, so commands run without an approval prompt. The local sandbox keeps the prompt.
- Before each turn the worker wakes the container (`created`, `started`, `unpaused`, or `already_running`) and records `sandbox_wake_ms` and `sandbox_wake_kind` on the event. After the turn, including a failed one, it hibernates the container according to `SANDBOX_HIBERNATE` or `--hibernate`: `stop` (default), `pause`, or `none`.
- Containers run as root. On Linux, files the agent creates in the workspace are therefore owned by root on the host.

Measure wake latency for each mode (20 cycles each; prints the Docker runtime first):

```sh
uv run python scripts/bench_wake.py
```
## Tests

```sh
uv run pytest
```

The tests use a scripted fake model, so they make no API calls. The database tests use `TEST_DATABASE_URL` (default `postgresql:///always_on_agent_test`) and truncate all tables before each test, so never point it at a database you care about. The Docker sandbox tests need a running Docker daemon and the `SANDBOX_IMAGE` image; without them they skip and say why.
