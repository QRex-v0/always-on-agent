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
- **Worker concurrency through processes, not threads.** `agent worker --loop --concurrency N` runs N single-threaded workers under a small supervisor. A child that dies makes the supervisor stop the rest and exit 1, so launchd restarts the set. SIGTERM becomes KeyboardInterrupt in each worker, which hands an in-flight event back immediately instead of after its 10-minute lease.
## Milestones

### M0: Orientation and plan (12:09-12:12)
Read the worker, database layer, sandbox, tests, and the mockup in `docs/design/mockup.png`. Checked tooling: PostgreSQL 17, OrbStack Docker, Node 24, uv, cached Playwright browsers, `cloudflared` already installed and running (another service on this Mac uses it). macOS auto-login is off, which matters for "start at boot" (see M5).

### M1: Data model and worker progress (12:12-12:15)
- `conversations` table (owner, title, last activity, sandbox state); new columns on `llm_calls`, `action_log`, `events`.
- `agent/budget.py`: pricing, budget day, per-user and global spend, user-facing messages.
- Worker: progress notifications, streamed text deltas, budget check before each model call, immediate failure on budget, sandbox awake/asleep recorded, SIGTERM handling, `--concurrency`, `--log-file` with rotation.
- Tests: `tests/test_progress.py` (16 tests). Full suite: 86 passed, 14 skipped (Firecracker: Lima VM is stopped).
- Checked by hand: the supervisor exits 0 on SIGTERM with no children left, and exits 1 after a child is killed, stopping the other child.
## Blockers
