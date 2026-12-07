# always-on-agent

## What it is

An always-on coding agent built from the pattern in Lee Robinson's Stanford CS146S talk "How always-on agents work": an event wakes the agent, it runs one turn and stops, its sandbox goes back to sleep, and all state lives in a database. Nothing stays in memory between events, so the worker process can exit, crash, or move at any time without losing a conversation.

## Architecture

For the invited-user browser app, run `uv run agent dev` after local setup. See
[deployment and local setup](docs/deploy.md) for PostgreSQL, Docker, launchd,
and Cloudflare Access instructions.

```mermaid
flowchart LR
    E["agent enqueue"] -->|"INSERT event + NOTIFY<br/>(one transaction)"| DB[("PostgreSQL<br/>events · messages<br/>action_log · llm_calls")]
    DB -->|"NOTIFY new_event<br/>(30 s fallback poll)"| W["Worker<br/>stateless · holds API keys"]
    W -->|"claim, lease, commit turn"| DB
    W -->|"docker exec"| S["Per-conversation Docker sandbox<br/>no keys · no network"]
    W -->|"Messages API"| A["Anthropic API"]
```

| Component | Code | Role in the talk |
|---|---|---|
| `agent enqueue` | `agent/cli.py`, `db.enqueue` | Trigger: an event that wakes the agent |
| PostgreSQL | `agent/schema.sql`, `agent/db.py` | Durable state: event queue, conversation history, audit log, cost log |
| Worker | `agent/worker.py`, `agent/loop.py` | Agent loop: runs one turn per event, then stops; holds the API keys |
| Docker sandbox | `agent/sandbox.py` (`DockerSandbox`) | Computer: where model-chosen commands run, isolated and asleep between turns |
| Firecracker sandbox (alternative) | `agent/firecracker.py`, `firecracker/` | Computer, as a microVM per conversation that sleeps as a memory snapshot ([docs/firecracker.md](docs/firecracker.md)) |
| Anthropic API | `agent/llm.py` | The model |

All three roles (state, loop, sandbox) run on one Mac mini today, but they are separated in the code. The database is reached only through `DATABASE_URL`, and the worker keeps no local state, so moving the database or adding workers is a config change. Moving the sandboxes to another Docker host also needs the workspace directory to be shared, because the file tools write the workspace on the worker's side.

## Key design decisions

**Lease plus fencing token.** A claim sets `lease_until` and increments `attempts`. Every later write (renewing the lease, recording the turn, releasing the event) checks `status = 'running' AND attempts = <my attempt>`. If a worker stalls past its lease and another worker re-claims the event, the stale worker's commit matches zero rows and is rolled back. After 3 attempts the event is marked `failed`.

**Claim with `FOR UPDATE SKIP LOCKED` plus a `NOT EXISTS` rule.** One `UPDATE ... WHERE id = (SELECT ... FOR UPDATE SKIP LOCKED)` lets concurrent workers each take a different event without blocking each other. The `NOT EXISTS` clause skips an event while an earlier event in the same conversation is still pending or running. Conversations therefore run in parallel, but each conversation's events run in order. A `failed` event does not block later ones.

**LISTEN/NOTIFY wake-up with a fallback poll.** `enqueue` sends `NOTIFY` in the same transaction as the insert, so the notification is delivered only on commit. The worker runs `LISTEN` before its first drain, so an event that arrives between startup and listening is not missed. A 30 s timeout on the wait acts as a fallback poll, and the log says which one woke the worker.

**Messages in one transaction, actions as they happen.** A turn's messages are written in one transaction, together with marking the event `done`, so a failed or crashed attempt leaves no partial history and a retry starts clean. `action_log` is written as the turn runs: an `intent` row before each tool call and `done`/`failed` after. It is never deleted, so it is the audit trail of every attempt. Each model call gets its own `llm_calls` row, committed right away, so failed attempts still show their cost.

**One container per conversation.** Each conversation gets a long-lived container, `aoa-<conversation_id>`, with its workspace bind-mounted at `/workspace`. The container runs with `--network none`, `--memory 1g`, `--cpus 1`, and `--pids-limit 256`. Commands run as the worker's own user (`--user`), with `--cap-drop ALL`, `no-new-privileges`, and a read-only image (`--read-only`, plus a 256 MiB tmpfs on `/tmp`); the workspace is the only other writable place. A container created by an older version with weaker flags is replaced on its next wake, keeping the workspace. No environment variables are passed in, and commands run under `env -i` with only `PATH`, `LANG`, and `HOME`, so the API keys never reach it. `--init` makes `docker stop` fast, because `sleep infinity` as PID 1 would ignore SIGTERM. Between turns the container is stopped (or paused, per `SANDBOX_HIBERNATE`). Because the container is the safety boundary, its commands run without an approval prompt.

**Firecracker microVMs as an alternative sandbox.** `--sandbox firecracker` gives each conversation its own microVM inside a Lima VM, because `/dev/kvm` exists on macOS only inside a nested-virtualization VM. Hibernating writes a memory snapshot and exits the VM, so it uses no RAM while asleep. Waking restores the snapshot with running processes intact, ready in about 210 ms, against about 135 ms for `docker start`, which loses them. Design, measurements, and what went wrong are in [docs/firecracker.md](docs/firecracker.md).

**Timeouts enforced inside the container.** Killing the host-side `docker exec` client does not stop the process in the container. Each command therefore runs as `timeout -s KILL <n> sh -c <cmd>` inside the container, which kills the command's whole process group. A host-side timeout of n + 5 s is only a backstop.

**Environment probe in a stable prompt prefix.** When a container is created, one probe command records the OS, architecture, Python version, sed flavor, and whether git, curl, and node are installed. The system prompt starts with this short Environment block (about 270 characters for the default image), plus network on/off and the working directory. The block is fixed per sandbox, so the prompt prefix stays identical across calls and turns. The model also knows to use GNU `sed -i` syntax here.

**`edit_file` tool.** `edit_file(path, old, new)` replaces exactly one occurrence of a string, with the same path confinement as the other file tools. If the text is missing, or appears more than once, it fails with an error that says how many times it was found and asks for more context. The tool descriptions steer the model to `edit_file` for small changes and keep `write_file` for new files and full rewrites, so the model needs fewer fragile shell edits.

## Measurements

Conditions: Mac mini M4 Pro, OrbStack, Docker server 29.8.2, image `python:3.12-slim`, empty workspace, a single run of `scripts/bench_wake.py` (20 cycles per mode).

| Sandbox wake | p50 (ms) | p95 (ms) |
|---|---|---|
| pause / unpause | 40 | 50 |
| stop / start | 78 | 88 |
| remove / create | 112 | 131 |

One real turn (3 model calls, `claude-sonnet-5-5`) took 5.6 s in total:

| Phase | Time | Share |
|---|---|---|
| Claim | 3 ms | |
| Sandbox create | 165 ms | 3% |
| Model calls | 5.2 s | 93% |
| Tools | 73 ms | |

For this workload, the model dominates latency, not sandbox wake-up. Wake-up speed matters when the environment is expensive to warm up (for example a headless browser), holds a lot of memory while idle, or must isolate untrusted multi-tenant work. That is where Firecracker memory snapshots pay off (see [BACKLOG.md](BACKLOG.md)).

Token overhead: each model call resends the system prompt and tool definitions, about 1.2k tokens today. Input also grows with each step and across turns, because the whole conversation history is resent.

## Bugs found and what they taught

| Symptom | Cause | Fix | Rule |
|---|---|---|---|
| A timed-out `sleep 100 \| cat` left processes running | `subprocess` with `shell=True` killed only `/bin/sh`; the grandchildren survived | Start a new session and `killpg` the group; in Docker, enforce the timeout inside the container | On timeout, kill the process doing the work, not just the one you started |
| Tool durations looked too long | The measured duration included the human approval wait | Record `exec_ms` (execution only) and `wall_ms` (including approval) separately | A metric's boundary must match its name; never mix human and machine time |
| Token totals were wrong | The final `end_turn` call was never recorded, and per-tool rows double-counted steps with several tool calls | `llm_calls`: one row per model call | Count every model call exactly once |

Verification habit: each fix's test was checked by reverting the fix and confirming that the test fails on the intended assertion.

## How it was built

The code was written by coding agents (Factory Droid) working in [Rex](https://www.superlogical.com/rex) terminal sessions on a Mac mini. [REVIEW.md](REVIEW.md) defines a cross-agent review for each stage: a second agent, without the author's context, walks a failure-mode checklist and tries to break the change. That review is still pending for Stages 2–4 (tracked in [BACKLOG.md](BACKLOG.md)).

## Run it

Prerequisites: [uv](https://docs.astral.sh/uv/), PostgreSQL 17, and Docker or OrbStack. For the Firecracker sandbox, also [Lima](https://lima-vm.io/) (`brew install lima`), then run `firecracker/setup.sh` once.

```sh
uv sync
createdb always_on_agent
createdb always_on_agent_test
docker pull python:3.12-slim
cp .env.example .env        # then set ANTHROPIC_API_KEY
```

The other settings in `.env.example` have working defaults: `DATABASE_URL`, `TEST_DATABASE_URL`, `AGENT_MODEL` (`claude-sonnet-5-5`), `SANDBOX_IMAGE`, `SANDBOX_NETWORK` (`none`), and `SANDBOX_HIBERNATE` (`stop`). The schema is applied automatically by every command.

```sh
uv run agent enqueue --conversation demo "create hello.py that prints hello, then run it"
uv run agent worker --once              # process one event, then exit
uv run agent worker --loop              # wait for events (LISTEN/NOTIFY)
uv run agent show --conversation demo   # history, tool calls, model calls, tokens, latencies
uv run agent run "..."                  # one-off task without the database (local sandbox, asks before each command)
uv run python scripts/bench_wake.py     # sandbox wake latency per mode
```

Tests:

```sh
uv run pytest
```

The tests use a scripted fake model and make no API calls. The database tests truncate all tables in `TEST_DATABASE_URL` before each test, so never point it at a database you care about. The Docker tests skip, with the reason, if Docker or the sandbox image is unavailable. The Firecracker tests skip if the daemon in the Lima VM is unreachable.

## Limitations and next steps

The full list is in [BACKLOG.md](BACKLOG.md). The top five:

1. **Context compaction.** History grows without bound and is resent every turn.
2. **Prompt caching.** The fixed prefix (about 1.2k tokens) is above the cache minimum, but `cache_control` is not set yet.
3. **Async approval.** Replace the blocking stdin prompt with an `awaiting_approval` state, ahead of tools with external side effects.
4. **Headless-browser wake experiment.** The Firecracker snapshot backend exists now ([docs/firecracker.md](docs/firecracker.md)). Next, measure "wake to browser ready" with a browser held in memory, against Docker stop/start and pause.
5. **Comparison with Grok Bot and Muse.** Compare where the agent loop runs, sandbox technology, state storage, wake triggers, and sleep strategy.
