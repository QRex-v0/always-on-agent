# BACKLOG.md

## Paused (2026-12-05, end of day)

**Done**
- Stages 1-3: agent loop; event-driven worker on PostgreSQL (leases + fencing, per-conversation ordering, LISTEN/NOTIFY); Docker sandbox per conversation.
- Environment probe + `edit_file`.
- Firecracker backend, one microVM per conversation (`--sandbox firecracker`). Monitor verdict: Accept (docs/firecracker-review.md).
- Always-on (log: docs/always-on-log.md, phases 0-14):
  - Telegram channel: link codes (guess cap 5 per chat per hour), poller, and an outbox that is the only sender.
  - Host tools: `notify`, `fetch` (SSRF-guarded, domain allowlist), `schedule_create/list/delete`.
  - Schedules: cron or interval, exactly-once firing across workers, budget skips with one notice per day.
  - Schedule changes the model asks for wait for Approve/Reject in Telegram (24 h expiry, untrusted-content warning). Checked live: one approved, one rejected.
  - Delivery policy per action type (`agent/delivery.py`): `notify` is at_least_once with a `#id` prefix; everything else is at_most_once. Ambiguous sends are listed under "Needs your check" in the web Activity view.
  - Web Activity view: schedules, timeline, pending approvals, unknown deliveries.
  - Errors are classified as transient or permanent. The worker and the Telegram sender retry only transient ones (timeouts, connection errors, 429, 5xx, overloaded). Permanent ones fail on the first try, with the error recorded.
  - Fixed: thinking blocks are dropped from resent history (their signatures broke every turn after a tool change).
- Tests: 251 passed, 14 skipped (Firecracker excluded), FakeLLM and FakeTelegram only.

**Headline numbers** (single runs, Mac mini M4 Pro, OrbStack / Lima nested virtualization)
- Idle wake to ready: Docker ~134 ms vs Firecracker snapshot restore ~212 ms.
- Memory state kept after wake: 20/20 Firecracker vs 0/20 `docker stop`.
- Hibernated Firecracker VM: 0 RAM, ~71 MiB snapshot on disk.
- One real Docker turn: sandbox 3% of time, model calls 93%.
- Conclusion: Firecracker's value is preserved memory state with zero idle RAM, not faster wake-up.
- Live always-on demo: a watched page changed and the Telegram notification arrived 5 min 0 s later (within one 5-minute interval). Each scheduled run cost 1-3 cents.

**Before relying on Firecracker long-running** (from the monitor's verdict)
- GC per-conversation disks and snapshots.
- Remove the test-only `crash` op from the production protocol.
- Move the daemon token out of the repo directory.
- Make the commit step fail when tests fail.

**Lessons from the always-on work**
- Stopping a process means checking that it stopped. Killing the launcher's shell left `agent dev` and a page server running; stop by process group, then confirm with `lsof` and `pgrep`.
- Stored model output belongs to the harness version that produced it. Thinking-block signatures were tied to the old tool list, so a tool change made every later turn fail with HTTP 400.
- Classify errors before retrying. The worker retried that 400 three times, and the Telegram sender retried "bot blocked" up to ten times.
- "The send failed" is not the same as "it was not delivered". A timeout after delivery caused a duplicate notify, so each external action needs a declared policy for ambiguous outcomes.
- Back off between attempts, not inside one call. The first outbox version used up every retry in milliseconds during a single outage.
- A model that can create recurring work needs a human gate. Schedule changes now wait for approval, and turns that read fetched content are marked as untrusted.
- Tell the model what it can see. A scheduled run in a new conversation could not see the files that its creating conversation had saved.
- Check before labeling. I logged the monitor's own probes as internet scanners and had to correct the log.
- Don't use the owner's real channels for tests without asking (now in AGENTS.md).
- uv's standalone Python on macOS has no system CA store, so HTTPS clients use certifi.

**Process lesson:** the author agent read the monitor's review file while it was being written, which broke review independence. Next time keep monitor output outside the author's view (separate branch or outside the repo).

**Next when resuming, in order**
1. Enforce "all conversation-state changes go through the event queue" (Parking lot), then context compaction. Scheduled conversations grow every run.
2. Rewrite README.md for a developer-community audience (the current one was written for interviewers), built around the Firecracker vs Docker finding and the always-on demo.
3. A write-up/article with the data.
4. The competitor-monitoring agent as the first real use case. It needs a browser in the sandbox; see the headless-browser experiment below.

**Machine state**
- launchd jobs `com.always-on-agent.web` (127.0.0.1:8787) and `com.always-on-agent.worker` run the latest code. The web app answers 503 "sign-in not configured" until `PUBLIC_HOSTNAME`, `CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD` and `ALLOWED_EMAILS` are set. No Telegram poller runs under launchd; Telegram works only through `agent dev`.
- Dev stack (`agent dev`) is stopped. The dev database has no live schedules, and one Telegram chat is linked there.
- The Lima VM `aoa-fc` is stopped to free memory. Run `limactl start aoa-fc` before using `--sandbox firecracker`.

## Parking lot
Parking lot for known gaps and ideas. Not being worked on now; pick items up deliberately, one stage at a time.

- **Context compaction.** Conversation history grows without bound, and every turn resends all of it. Summarize or trim old turns, and measure the effect on input tokens and on prompt-cache hits.
- **Before adding compaction: enforce "all conversation-state changes go through the event queue".**
  1. AGENTS.md + REVIEW.md: state the rule.
  2. Architecture test: fail if any module other than `agent/db.py` contains INSERT/UPDATE/DELETE on `messages`.
  3. Optimistic concurrency: add `conversations.version`. A turn reads it when loading history, and `complete_event` writes only if the version is unchanged (then increments it); otherwise it raises and the event is retried. Test: a concurrent out-of-band write between load and commit makes the turn retry instead of committing on stale history.
- **Review permanent failures.** Events failed with stop reason `error` and outbox rows whose error starts with "not retried (permanent)" were classified as permanent. Review them periodically (a query or an Activity filter) for transient errors that are missing from the retry lists in `worker.is_transient` and `telegram._is_permanent_status`.
- **Async approval.** Replace the blocking stdin prompt with an `awaiting_approval` state. Auto-approve `env` actions once they are sandboxed; require approval for `external` ones.
- **Blocking vs skipping a failed event per conversation.** Today a `failed` event is skipped and later events on its conversation run. Conversations with external actions should block instead.
- **Retry reconciliation.** Before retrying, reconcile `action_log` rows that have `intent` but no `done`. Needed once external tools exist.
- **Test hardening.** The process-group test should track the child PID through a pid file and poll, instead of sleeping for a fixed time.
- **Cross-agent review** of each stage using `REVIEW.md`.
- **Optional experiment:** a SQLite backend behind the same `db` interface.
- Compare sandbox wake latency on OrbStack vs Docker Desktop with `bench_wake.py` (same code, different runtime).
- **Real schema migrations.** Adopt numbered SQL files plus a `schema_migrations` table before the first real user data exists. Today `schema.sql` holds only `CREATE ... IF NOT EXISTS` statements, so a column change on an existing database needs a manual reset.
- **Headless-browser wake experiment.** Measure "wake to browser ready" for Docker stop/start and pause/unpause against a Firecracker snapshot restore (`scripts/bench_firecracker.py` with a browser instead of `--hold-mib`). This is where memory snapshots should pay off. Needs a rootfs with a browser.
- **Firecracker follow-ups** (see docs/firecracker.md, Limitations): garbage-collect data disks and snapshots of old conversations; a network option (tap + NAT in the Lima VM); the jailer; on-demand uffd loading for VMs with GiBs in use; move the daemon token out of the repo; run on a Linux host without Lima and compare.
- **Compare implementations with Grok Bot and Muse:** where the agent loop runs, sandbox technology, state storage, wake triggers, and sleep strategy.
- Reuse one HTTP client across events in the worker; check whether the first model call of each turn is slower (TLS setup).
- **Prompt caching.** The fixed prefix is now ~1.2k tokens, above the cache minimum; add `cache_control` and measure per-turn input cost before/after.
- **First model call of a turn is slower** (3222 ms and 2043 ms vs ~1000 ms); verify with more turns, then reuse the HTTP client.
- **Architecture option: main agent with sub-agents.** A main conversation agent that delegates to sub-agents (as Grok Bot and Muse do). Decide whether and when to adopt it.
