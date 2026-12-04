# BACKLOG.md

Parking lot for known gaps and ideas. Not being worked on now; pick items up deliberately, one stage at a time.

- **Context compaction.** Thread history grows without bound, and every turn resends all of it. Summarize or trim old turns, and measure the effect on input tokens and on prompt-cache hits.
- **Wake-up latency metric.** Add `events.claimed_at` and report enqueue-to-claim latency.
- **Per-thread sandbox.** All threads share `./workspace`, so files leak across threads.
- **Async approval.** Replace the blocking stdin prompt with an `awaiting_approval` state. Auto-approve `env` actions once they are sandboxed; require approval for `external` ones.
- **Blocking vs skipping a failed event per thread.** Today a `failed` event is skipped and later events on its thread run. Threads with external actions should block instead.
- **Retry reconciliation.** Before retrying, reconcile `action_log` rows that have `intent` but no `done`. Needed once external tools exist.
- **Test hardening.** The process-group test should track the child PID through a pid file and poll, instead of sleeping for a fixed time.
- **Cross-agent review** of each stage using `REVIEW.md`.
- **Optional experiment:** a SQLite backend behind the same `db` interface.
