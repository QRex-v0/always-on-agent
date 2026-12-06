# BACKLOG.md

## Paused (2026-12-05)

**Done**
- Stages 1-3: agent loop; event-driven worker on PostgreSQL (leases + fencing, per-conversation ordering, LISTEN/NOTIFY); Docker sandbox per conversation.
- Environment probe + `edit_file`.
- Firecracker backend, one microVM per conversation (`--sandbox firecracker`). Monitor verdict: Accept (docs/firecracker-review.md).

**Headline numbers** (single runs, Mac mini M4 Pro, OrbStack / Lima nested virtualization)
- Idle wake to ready: Docker ~134 ms vs Firecracker snapshot restore ~212 ms.
- Memory state kept after wake: 20/20 Firecracker vs 0/20 `docker stop`.
- Hibernated Firecracker VM: 0 RAM, ~71 MiB snapshot on disk.
- One real Docker turn: sandbox 3% of time, model calls 93%.
- Conclusion: Firecracker's value is preserved memory state with zero idle RAM, not faster wake-up.

**Before relying on Firecracker long-running** (from the monitor's verdict)
- GC per-conversation disks and snapshots.
- Remove the test-only `crash` op from the production protocol.
- Move the daemon token out of the repo directory.
- Make the commit step fail when tests fail.

**Process lesson:** the author agent read the monitor's review file while it was being written, which broke review independence. Next time keep monitor output outside the author's view (separate branch or outside the repo).

**Next when resuming, in order**
1. Rewrite README.md for a developer-community audience (the current one was written for interviewers), built around the Firecracker vs Docker finding.
2. A write-up/article with the data.
3. The competitor-monitoring agent as the first real use case. It needs a browser in the sandbox; see the headless-browser experiment below.

**Machine state:** the Lima VM `aoa-fc` is stopped to free memory. Run `limactl start aoa-fc` before using `--sandbox firecracker`.

## Parking lot
Parking lot for known gaps and ideas. Not being worked on now; pick items up deliberately, one stage at a time.

- **Context compaction.** Conversation history grows without bound, and every turn resends all of it. Summarize or trim old turns, and measure the effect on input tokens and on prompt-cache hits.
- **Before adding compaction: enforce "all conversation-state changes go through the event queue".**
  1. AGENTS.md + REVIEW.md: state the rule.
  2. Architecture test: fail if any module other than `agent/db.py` contains INSERT/UPDATE/DELETE on `messages`.
  3. Optimistic concurrency: add `conversations.version`. A turn reads it when loading history, and `complete_event` writes only if the version is unchanged (then increments it); otherwise it raises and the event is retried. Test: a concurrent out-of-band write between load and commit makes the turn retry instead of committing on stale history.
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
