# BACKLOG.md

## Paused (2026-12-05, end of day)

**Where things stand**
- Web app (sign-in through Cloudflare Access) with chat and an Activity view: schedules, a timeline of runs, fetches and notifications, pending approvals, and deliveries that need checking.
- Telegram: link codes (at most 5 wrong guesses per chat per hour), a long-polling poller, and an outbox that is the only sender. It answers Telegram messages, and any turn can `notify` the owner.
- Schedules: cron or interval, exactly-once firing across workers, and budget skips with one notice per day. Creates and deletes the model asks for wait for Approve/Reject in Telegram (24 h expiry, with a warning when the turn read fetched content). Checked live: one approved, one rejected.
- `fetch`: SSRF-guarded, domain allowlist, and the turn is marked tainted with the hosts it read.
- Delivery policy registry per external action (`agent/delivery.py`): implemented and tested. `notify` is at_least_once with a visible `#id`. Everything else, including undeclared types, is at_most_once. The model cannot set it.
- Error classification: implemented and tested. The worker and the Telegram sender retry only transient errors (timeouts, connection errors, 429, 5xx, overloaded). Permanent 4xx errors fail on the first attempt, with the error recorded.
- Fixed today: thinking blocks are dropped from resent history (see Harness versioning).
- Earlier stages: agent loop, event-driven worker on PostgreSQL, a Docker sandbox per conversation, environment probe + `edit_file`, and a Firecracker backend (monitor verdict: Accept, docs/firecracker-review.md).
- Tests: 251 passed, 14 skipped (Firecracker excluded), with FakeLLM and FakeTelegram only. Full log: docs/always-on-log.md, phases 0-14.

**Machine state**
- launchd `com.always-on-agent.web` (127.0.0.1:8787) and `.worker` were restarted at 21:22 on commit eda1bc4. `/healthz` returns 200. `/` returns 503 until `PUBLIC_HOSTNAME`, `CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD` and `ALLOWED_EMAILS` are set.
- No Telegram poller runs under launchd, so Telegram works only while `agent dev` runs. The dev stack is stopped. The dev database has no live schedules and one linked chat.
- The Lima VM `aoa-fc` is stopped. Run `limactl start aoa-fc` before using `--sandbox firecracker`.

**Headline numbers** (single runs, Mac mini M4 Pro, OrbStack / Lima nested virtualization)
- Idle wake to ready: Docker ~134 ms vs Firecracker snapshot restore ~212 ms. Memory state kept after wake: 20/20 Firecracker vs 0/20 `docker stop`. A hibernated VM uses 0 RAM and a ~71 MiB snapshot.
- One real Docker turn: sandbox 3% of time, model calls 93%. Firecracker's value is preserved memory state with zero idle RAM, not faster wake-up.
- Always-on demo: the Telegram notification arrived 5 min 0 s after the watched page changed (within one 5-minute interval). Each scheduled run cost 1-3 cents.

**Lessons**
- Verify the outcome, not the action. Killing the launcher's shell left `agent dev` running; stop by process group, then confirm with `lsof` and `pgrep`.
- Stored model output is bound to the harness that produced it. A tool change made old thinking signatures fail every turn with HTTP 400.
- Classify errors before retrying. That 400 was retried 3 times, and "bot blocked" up to 10 times.
- "The send failed" does not mean "not delivered". A timeout after delivery duplicated a notify, so every external action needs a declared delivery policy.
- Back off between attempts, not inside one call. The first outbox used up every retry in milliseconds during one outage.
- Recurring work created by the model needs a human gate, and taint tracking for what the turn read.
- Tell the model what it can see. A scheduled run in a new conversation could not see the files its creator had saved.
- Check before labeling. The monitor's own probes were first logged as internet scanners.
- Don't test on the owner's real channels without asking (AGENTS.md). uv's standalone Python on macOS needs certifi for HTTPS.
- Review independence: the author read the monitor's review while it was being written. Keep monitor output out of the author's view.

**Next when resuming, in order**
1. Single-writer rule, then compaction and fresh-context scheduled runs (Parking lot).
2. Harness versioning, before the next tool or system-prompt change.
3. Prompt caching, with the first-call and streaming latency measurements.
4. README for a developer audience plus the article, with the building-blocks scorecard.
5. Competitor-monitoring agent as the first real use case (needs a browser in the sandbox).

**Before relying on Firecracker long-running** (from the monitor's verdict): GC per-conversation disks and snapshots; remove the test-only `crash` op; move the daemon token out of the repo; make the commit step fail when tests fail.

## Parking lot
Known gaps and ideas, not being worked on now. Each entry gives what, why, and when to do it. Pick items up deliberately, one stage at a time.

### Conversation state
- **Harness versioning.** Pin each conversation to the harness version (system prompt + tools) it started with. New tools or system prompts apply only to new conversations. Changes that must reach running conversations are appended as a note or system message, never made by editing history. Why: stored thinking signatures and tool calls are bound to the prompt and tools that produced them. Today's fix only strips thinking blocks on the client. When: before the next tool or prompt change; also compare the API's `thinking.block_binding.prefix_mismatch_behavior: "drop_block"` with the client-side stripping.
- **Single-writer rule (before compaction).** All conversation-state changes go through the event queue:
  - State the rule in AGENTS.md and REVIEW.md.
  - Add an architecture test that only `agent/db.py` writes `messages`.
  - Add `conversations.version`, checked and bumped in `complete_event`, so a turn that loaded stale history raises and retries. Test it with an out-of-band write between load and commit.

  Why: compaction adds a second writer of history. When: the first step of the compaction work.
- **Context compaction.** Enqueue an internal `compact` event right after a turn, while the provider cache is warm, so the conversation is ready when the user returns. Layers: recent turns kept verbatim, old tool output trimmed by fixed rules, then a structured LLM summary (decisions, open tasks, preferences, failed approaches, key paths/IDs). Why: history grows without bound and every turn resends it. When: after the single-writer rule; measure input tokens and cache hits before and after.
- **Scheduled runs from a fresh context.** Start each run from a small fresh context plus a persisted state note (for example, the last page hash) instead of the conversation's growing history. Why: every run resends all earlier runs. When: with compaction, or before any long-running watch.
- **Sub-agents as child conversations.** Add `parent_conversation_id`; when a child finishes, it enqueues an event on the parent. Use different models per role (a fast main agent, stronger helpers). When: the first task that needs parallel or long-running helpers (likely competitor monitoring).
- **Blocking vs skipping a failed event per conversation.** Today a `failed` event is skipped and later events on its conversation run. Conversations with external actions should block instead. When: before adding external actions beyond notify and schedules.
- **Retry reconciliation.** Before retrying, reconcile `action_log` rows that have `intent` but no `done`. The outbox delivery policy covers `notify` today. When: the next external tool that does not go through the outbox.

### Cost and latency
- **Prompt caching.** Add `cache_control` and keep the prefix byte-stable: system prompt, environment block and tools first, volatile content last, history append-only. Warm the cache when the user starts typing only if the prefix is long enough for time-to-first-token to matter; set that threshold after measuring. Why: the fixed prefix is ~1.2k tokens (above the cache minimum), and nothing is cached today. When: the next cost or latency work.
- **Slow first model call per turn** (3222 ms and 2043 ms vs ~1000 ms). Confirm with more turns, then reuse one HTTP client across events in the worker (TLS setup is the suspect). When: together with the prompt-caching measurements.
- **Silence after tool results.** Log raw SSE event types with timestamps to explain the 3-4 s pause after tool results before attributing it to the provider. When: before any latency claim in the README or article.

### Safety
- **Automatic reviewer for risky external actions.** A separate model sees the proposed action, the user's own instructions, the policy, and provenance (not raw untrusted text, not the agent's reasoning), and fails closed on timeout. Generalize taint tracking beyond `fetch`. Why: a human cannot approve every action. When: the next external action type, or when approvals become frequent.
- **Async approval for sandbox commands.** Replace the blocking stdin prompt with an `awaiting_approval` state. Auto-approve `env` actions once sandboxed, and require approval for `external` ones. When: with the automatic reviewer.
- **Review permanent failures.** Periodically review events failed with stop reason `error` and outbox rows marked "not retried (permanent)", looking for transient errors missing from `worker.is_transient` and `telegram._is_permanent_status`. When: weekly once real traffic exists.

### Runtime and operations
- **Scheduler timing.** Decide the policy for runs missed while the worker was down (today: fire once, then jump to the next slot). Reduce the start delay of up to 20 s (LISTEN/NOTIFY, or sleep until the next due time). When: before schedules where timing matters.
- **Durable execution.** Revisit Temporal (or an agent-native runtime such as Cloudflare Agents) once sub-agents, async approval and timers all exist. The hand-rolled design already maps onto it: event to workflow, tool call to activity, `messages`/`action_log` to event history, Telegram button presses to signals. When: all three exist.
- **launchd for 24/7.** User LaunchAgents start only after login, and there is no launchd job for the Telegram poller yet. Use a LaunchDaemon (and add a poller job) if the service must run unattended across reboots. When: before relying on it 24/7.
- **Real schema migrations.** Adopt numbered SQL files plus a `schema_migrations` table. Why: `schema.sql` holds only `CREATE ... IF NOT EXISTS`, so a column change needs a manual reset. When: before the first real user data.
- **Optional experiment:** a SQLite backend behind the same `db` interface.

### Sandbox
- **Headless-browser wake experiment.** Measure "wake to browser ready" for Docker stop/start and pause/unpause against a Firecracker snapshot restore (`scripts/bench_firecracker.py` with a browser instead of `--hold-mib`). Why: this is where memory snapshots should pay off. When: with the competitor-monitoring agent (needs a rootfs with a browser).
- **Firecracker follow-ups** (docs/firecracker.md, Limitations): a network option (tap + NAT in the Lima VM), the jailer, on-demand uffd loading for VMs with GiBs in use, and a Linux host without Lima for comparison.
- Compare sandbox wake latency on OrbStack vs Docker Desktop with `bench_wake.py`.
- **Test hardening.** The process-group test should track the child PID through a pid file and poll, instead of sleeping for a fixed time.

### Writing and review
- **Building-blocks scorecard for the README/article.** Score the 8 agent product building blocks (durable workflows, computer use, memory & skills, triggers & schedules, connectors & auth, channels, payments & identity, evals & observability) with this project's status for each. When: the README rewrite.
- **Compare with Grok Bot and Muse:** where the agent loop runs, sandbox technology, state storage, wake triggers, sleep strategy. When: for the article.
- **Cross-agent review** of each stage using `REVIEW.md`.
