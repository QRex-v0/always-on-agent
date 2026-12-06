# Web app log

Goal: turn the always-on agent into a web app for a few invited friends (see the task brief in the first commit message of this series). This log records milestones, decisions, blockers, and time spent.

Session start: 2026-12-05 12:09 PST.

## Plan

| # | Milestone | Done when |
|---|---|---|
| M0 | Orientation and plan | This log exists |
| M1 | Data model and worker progress | `conversations` table, per-attempt step rows, model text stored, cost per call, NOTIFY on every turn change, live text deltas, budget enforced before every model call, worker concurrency; unit tests pass |
| M2 | Web server | Cloudflare Access JWT auth + allowlist + dev mode, conversation API with ownership checks, budgets and rate limit at enqueue, SSE stream driven by LISTEN/NOTIFY; API tests pass |
| M3 | Frontend | Three-column UI per the mockup, mobile stacking, live streaming, tool cards, last-turn panel |
| M4 | Playwright end-to-end tests | The four required scenarios pass |
| M5 | Local run and launchd | `uv run agent dev` starts everything; launchd worker + web services restart on crash and at login |
| M6 | docs/deploy.md | Exact Cloudflare Tunnel + Access steps |
| M7 | Independent review and final summary | Review by a separate agent, fixes, final summary here |

## Decisions

- **Live progress goes through PostgreSQL, not worker-to-web sockets.** The worker sends `pg_notify('turn_progress', {conversation, event, kind})` after every change it commits (claimed, sandbox wake, model call, tool start/end, done, failed, sandbox asleep). The web server re-reads the database on each notification, so a lost notification only delays an update. The one exception is model text deltas: they ride in the notification payload (split to stay under the 8000-byte limit), because writing every token to a table would be wasteful. They are best-effort, and the final text arrives in the `llm_calls` row.
- **Model text is streamed.** `AnthropicLLM.complete(on_text=...)` uses the streaming API. The loop passes `on_text` only to models that set `streams_text = True`, so the scripted test models need no change.
- **Rows carry their attempt number.** `llm_calls.attempt` and `action_log.attempt` let the UI show only the latest attempt of a retried event. Model text is stored in `llm_calls.text`, and cost in `llm_calls.cost_usd`, priced when written.
- **Schema changes stay idempotent.** New columns use `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` in `schema.sql`, so existing databases upgrade automatically. A real migrations tool is still in the BACKLOG.
- **Budgets.** Two caps in config: `USER_DAILY_BUDGET_USD` (default $1) and `GLOBAL_DAILY_BUDGET_USD` (default: the existing `DAILY_BUDGET_USD`, $5). The budget day starts at 00:00 in `BUDGET_TIMEZONE` (default UTC). Spend is the sum of `llm_calls.cost_usd` since the start of the day. Older rows without a cost are priced from their tokens. Prices are config, defaulting to Sonnet 5.5 list prices ($2 / $10 / $2.50 / $0.10 per million input / output / cache-write / cache-read tokens). The worker checks both caps before every model call. Over budget, the event fails at once with `stop_reason = 'budget'` and a user-facing message; it is not retried, because nothing changes until the day rolls over. One model call can still overshoot by that call's cost (a few cents).
- **Worker concurrency through processes, not threads.** `agent worker --loop --concurrency N` runs N single-threaded workers under a small supervisor. A child that dies makes the supervisor stop the rest and exit 1, so launchd restarts the set. SIGTERM becomes KeyboardInterrupt in each worker, which hands an in-flight event back immediately instead of after its 10-minute lease.- **Web stack: FastAPI + uvicorn, sync psycopg pool, one async LISTEN connection, no frontend build.** The rest of the project is synchronous Python on psycopg, and FastAPI runs plain `def` endpoints in a thread pool, so the web server reuses the same query style and the shared `budget` module unchanged. Only the SSE stream and the LISTEN hub are async. The frontend is plain HTML, CSS, and JavaScript served from `agent/web/static/`, which keeps "one command to run it" true and leaves nothing to rebuild. SSE rather than WebSocket: traffic is one-way (server to browser), messages go through normal POSTs, SSE reconnects by itself, and it passes through Cloudflare without extra configuration.
- **SSE design.** One stream per signed-in user (`/api/stream`). The hub looks up each notified conversation's owner (cached) and forwards the note only to that owner's streams. Each stream turns a burst of notes into: text deltas as they are, then one fresh turn snapshot per changed event, one sidebar row per changed conversation, and the budget if it may have changed. Snapshots are idempotent, so the browser just replaces its copy. After a reconnect (browser or LISTEN connection), the browser refetches. A heartbeat comment every 15 s keeps idle streams open through Cloudflare's 100 s idle timeout.
- **Auth.** Only the `Cf-Access-Jwt-Assertion` header counts. It must be RS256-signed by a key from `https://<team>/cdn-cgi/access/certs` (fetched and cached by PyJWKClient, refetched on an unknown key ID), with the configured AUD, the team issuer, and a valid expiry (30 s skew). The email claim is lowercased and must be in `ALLOWED_EMAILS`. Other identity headers, including `Cf-Access-Authenticated-User-Email`, are ignored. Without `PUBLIC_HOSTNAME`, `CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD`, and `ALLOWED_EMAILS`, the server answers 503 "not configured" to everyone (fails closed). The token is never logged.
- **Dev mode can't be enabled by accident.** It exists only as a command-line flag (`agent web --dev-user EMAIL`), never as an environment variable or `.env` setting, so the launchd service (which doesn't pass it) can't pick it up. It refuses to start unless bound to loopback, and refuses `WEB_PORT`, the port the tunnel points at (dev defaults to `WEB_PORT + 1`). It also rejects every request that carries a Cloudflare header (`Cf-Ray`, `Cf-Connecting-Ip`, `CDN-Loop`, ...), so even a tunnel pointed at the dev port serves nobody. The UI shows a DEV MODE badge.
- **Hostname.** `PUBLIC_HOSTNAME` is used for the Host check (requests for any other host get 421) and appears nowhere in code. Cross-site writes are blocked by requiring JSON bodies and an `Origin` that matches the request's `Host`.
- **Enqueue checks run in one transaction under a per-user advisory lock:** message size, ownership (someone else's conversation is a 404), a turn already in progress (409), the rate limit (default 5 per minute and 60 per hour, counted from `events`, so it survives restarts; 429 with `Retry-After`), then both budgets (402 with the explanation). The lock makes the rate limit hold under concurrent requests (tested with 8 parallel sends against a limit of 3).
- **Users see generic errors.** A failed turn shows "internal error" rather than the exception text. The one exception is the budget message, which is written for users.

## Milestones

### M0: Orientation and plan (12:09-12:12)
Read the worker, database layer, sandbox, tests, and the mockup in `docs/design/mockup.png`. Checked tooling: PostgreSQL 17, OrbStack Docker, Node 24, uv, cached Playwright browsers, `cloudflared` already installed and running (another service on this Mac uses it). macOS auto-login is off, which matters for "start at boot" (see M5).

### M1: Data model and worker progress (12:12-12:15)
- `conversations` table (owner, title, last activity, sandbox state); new columns on `llm_calls`, `action_log`, `events`.
- `agent/budget.py`: pricing, budget day, per-user and global spend, user-facing messages.
- Worker: progress notifications, streamed text deltas, budget check before each model call, immediate failure on budget, sandbox awake/asleep recorded, SIGTERM handling, `--concurrency`, `--log-file` with rotation.
- Tests: `tests/test_progress.py` (16 tests). Full suite: 86 passed, 14 skipped (Firecracker: Lima VM is stopped).
- Checked by hand: the supervisor exits 0 on SIGTERM with no children left, and exits 1 after a child is killed, stopping the other child.
### M2: Web server (12:15-12:22)
- `agent/web/`: `settings.py`, `auth.py` (Cloudflare Access verification, allowlist, dev mode), `store.py` (owner-scoped reads, turn snapshots, enqueue with all checks), `hub.py` (LISTEN fan-out), `app.py` (pages, JSON API, SSE, security headers, Host and Origin checks).
- `agent web [--dev-user EMAIL]`.
- Tests: `tests/test_web.py` (41 tests, including a live uvicorn server for the SSE stream and 8 kinds of invalid tokens). Full suite: 127 passed, 14 skipped.

### M3: Frontend (about 10 minutes of active work)
- Added a responsive three-column chat with tool cards, live model text, sandbox state, and last-turn metrics. Inter and JetBrains Mono are served locally with their licenses.
- A real browser turn completed in 5.2 seconds before the interruption, but that run did not establish that partial text rendered. The Chromium regression test holds the model call open until the browser sees its text, then verifies actual Docker output, tool-card collapse, sandbox sleep, and the mobile layout.
- Validation: 42 web API and browser tests passed. `node --check` passed.

### M4: Playwright acceptance tests (about 2 minutes)
- All four Chromium scenarios passed: invited user streams a turn and sees real Docker output; uninvited user gets 403; a budget-exhausted user gets 402 and no new event; a second user cannot open the first user's conversation and can start their own.
- Tests use locally signed JWTs and a test public key, not a live Cloudflare account. The worker uses a deterministic model response, not a paid API.

### M5: Local startup and launchd definitions (about 5 minutes)
- `uv run agent dev` supervises a loopback-only fake-user web server and a Docker worker, with networking off and an isolated PostgreSQL database.
- Generated login and boot jobs for both services, with `KeepAlive` and `RunAtLoad`. The generator writes files only, not macOS settings. A fresh-database startup smoke test served the fake user and started the idle worker, then stopped both with SIGTERM. `plutil` validated all four definitions. Actual launchd integration and reboot still need authorization and a boot-ready Docker runtime.

### M6: Deployment guide (about 3 minutes)
- Added `docs/deploy.md` with local setup, login and boot service installation, and the order for setting up Cloudflare Access before publishing the tunnel route. Checked dashboard steps against Cloudflare's current documentation. No Cloudflare account, DNS, credentials, or macOS settings were changed.

### M7: Release verification (about 4 minutes)
- Serialized model admission through the committed `llm_calls` usage row with a PostgreSQL advisory lock. Tool execution is outside the lock. A two-worker test observed the second worker waiting, then rejecting the call as soon as the first worker's usage committed.
- Final offline suite: 133 passed, 14 skipped because the optional Firecracker daemon was unavailable. All four required Chromium scenarios passed with real PostgreSQL and Docker. `node --check` passed. Pytest reported one deprecation warning from the Playwright plugin.

## Final status

The authenticated browser UI, owner-scoped history and streams, PostgreSQL-backed rate limit, budget rejection, and per-conversation offline Docker are implemented. The dev launcher, launchd file generator, and [deployment guide](deploy.md) are in place.

Not production-verified:

- **Strict dollar ceiling:** Admission stops once recorded spend reaches the budget, and concurrent workers cannot race past that check. An already-admitted call can still push spend over the limit, and provider usage from an interrupted request may not be available. This is not a hard billing ceiling. It needs a reliable pre-call cost bound and durable accounting for in-flight calls before treating these numbers as guaranteed caps.
- **Mac boot:** The generated login and boot plists passed `plutil`. They were not installed or reboot-tested. The configured login-managed Docker and PostgreSQL need a boot-ready setup for service before GUI sign-in. No system settings were changed.
- **Cloudflare:** Access JWTs were verified against local test keys, not a live Access deployment. The account owner must finish the dashboard steps and verify the public sign-in.
- **Independent review:** Not run for this implementation.

## Blockers encountered

### Review fix 1: Concurrent budget reservations

The global lock now covers only a two-second-bounded database reservation transaction. Anthropic's input estimate is padded by 25% plus 256 tokens, priced at the highest configured input rate, and combined with the maximum output charge. The worker settles successful calls against actual usage and retains the reservation on interruption. SDK retries are disabled for the default worker client so one reservation does not cover multiple automatic requests. The provider count is an estimate, not a contractual billing bound; configured prices must match the deployed model.

Tests cover overlapping calls by different users, rejection while another reservation is outstanding, and interrupted streams remaining charged.

### Review fix 2: Idle container cleanup and conversation cap

Docker workers remove stopped web conversation containers idle for 24 hours by default, without deleting workspaces or history. Pending/running conversations are skipped and a conversation row lock coordinates removal with enqueue. The web API limits each owner to 50 conversations by default and allows follow-ups at the limit. Configure `SANDBOX_IDLE_HOURS` and `MAX_CONVERSATIONS_PER_USER` to change these defaults. Tests exercise removal and recreation with real Docker, queued-turn protection, and cap isolation.

### Review fix 3: Separate rotating worker logs

With `--concurrency N --log-file worker.log`, the supervisor keeps `worker.log` and children use stable `worker.worker-1.log` through `worker.worker-N.log` paths. The supervisor test verifies that no child shares a rotating file with another child or the supervisor.

### Review fix 4: Anthropic request timeout

The default Anthropic client uses an explicit 120-second SDK timeout for token estimation and generation, with no automatic retries. For streaming this is a transport timeout, not a total turn deadline. The offline client test verifies the configured timeout and retry policy. No launchd jobs were installed or restarted during the fixes.

After all four fixes, 139 tests passed (including the four Chromium scenarios), 14 Firecracker tests skipped, and `node --check` passed. LaunchAgent installation and restart verification are pending explicit approval.

- The Droid session paused on upstream Anthropic linked billing, not the web app budget. Continued without a paid model request by using a deterministic model double and the real Docker sandbox.

## Real-model end-to-end check (2026-12-05, after billing was restored)

Ran against `uv run agent dev` (dev auth as `dev@localhost`, separate `always_on_agent_dev` database, Docker sandbox with no network, `claude-sonnet-5-5`). A headless Chromium session opened `http://127.0.0.1:8788/`, started a new conversation, and sent: run `python3 -c "import platform; print(platform.python_version())"` with bash, then explain the result in about 80 words.

**Turn.** The status line went `Working · step 1` → `Working · step 2` → `Turn done · 2 model calls · sandbox going to sleep`, then the sidebar showed `asleep · 2 steps`. One bash tool card showed `exit 0 · 117 ms` with output `3.12.16`. The answer correctly reported Python 3.12.16. Total turn time was 3.9 s.

**"Last turn" panel against the database** (event 3, two `llm_calls` rows, both `reserved = false`, attempt 1):

| Panel | Shown | Database | Source |
|---|---|---|---|
| Enqueue → claim | 4 ms | 4 ms | `events.claimed_at - created_at` |
| Sandbox wake | 241 ms | 241 ms (`created`) | `events.sandbox_wake_ms` |
| Tokens in | 2,512 | 1,209 + 1,303 (no cache tokens) | `llm_calls.input_tokens` + cache columns |
| Tokens out | 226 | 65 + 161 | `llm_calls.output_tokens` |
| Model calls | 79% · 3.1 s | 1,216 + 1,867 = 3,083 ms | `llm_calls.latency_ms` |
| Tools | 3% · 117 ms | 117 ms | `action_log.exec_ms` |
| Other | 11% · 441 ms | 3,882 − 3,083 − 241 − 117 = 441 ms | remainder of `finished_at - claimed_at` |

**Budget accounting.** The two calls cost $0.003068 and $0.004216 (`llm_calls.cost_usd`). Recomputing from the tokens at the configured prices ($2 / $10 per million) gives the same $0.007284. `/api/me` reported `user_spent` 0.0177 before and 0.0250 after, a difference of $0.0073. The header changed from `Today: $0.98 of $1.00 budget left` to `$0.97`. No reservation rows were left behind.

**Streaming.** For a turn without tools (about 250 words), the browser received the text in small pieces from 1.6 s to 7.5 s after Send, so streaming works end to end. After a tool call, the step-2 answer arrived in one burst at the end of the turn. Timestamps showed the cause is upstream:

- The worker's own `pg_notify` deltas for step 2 all went out within 8 ms, just before the call finished.
- Direct calls to `api.anthropic.com` (SDK 2.17.0, no proxy), run twice, gave the same result. With no tool history, 85–88 text deltas streamed over about 3 s. With the same request after a `tool_result` block, the API sent nothing (not even `message_start`) for 3.4–3.8 s, then sent all 75–96 deltas within 10 ms.

The Anthropic streaming docs don't describe this. The app relays text as soon as it arrives. While the API holds the response, the UI shows the step's "Thinking…" indicator. No app change was made for this.

**Services.** The login LaunchAgents `com.always-on-agent.web` and `com.always-on-agent.worker` are installed in the user's GUI domain (no sudo). Killing each process restarted it under a new process ID, and `/healthz` returned 200. They start at login, not at boot, and have not been reboot-tested.
