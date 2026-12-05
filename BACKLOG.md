# BACKLOG.md

Parking lot for known gaps and ideas. Not being worked on now; pick items up deliberately, one stage at a time.

- **Context compaction.** Conversation history grows without bound, and every turn resends all of it. Summarize or trim old turns, and measure the effect on input tokens and on prompt-cache hits.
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
