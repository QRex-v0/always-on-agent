# REVIEW.md

How code in this repo gets reviewed. The author agent never reviews its own work: a second agent, ideally from a different vendor and without the author's session context, reviews every stage before it is merged.

Core rule: **verify, don't trust.** A claim like "this handles timeouts" counts only after a command or test shows it. "The agent said it's done" and "it was verified to run" are different states; report which one you have.

## Failure-mode checklist

Walk the diff against each category. For each one that applies, either point to the test that covers it or write a short experiment that tries to break it.

### 1. Resource lifecycle under failure
- When something times out, crashes, or is cancelled, who cleans up child processes, temp files, sockets, containers?
- Process groups: does a timeout kill the whole tree, not just the direct child? (Stage 1 bug: `sleep 100 | cat` left an orphan.)
- Are file handles and connections closed on every exit path (use context managers)?

### 2. Time and clocks
- Durations and timeouts use a monotonic clock (`time.perf_counter` / `time.monotonic`); event timestamps use wall clock (`time.time` / `datetime`). Never mix them.
- Is every external call bounded by a timeout? What happens when it fires?

### 3. Partial failure and crash recovery
- If the process dies between two steps, what state is left behind? Can a restart tell what finished?
- Is state that must survive a restart written to the database before it is acted on (intent before action)?

### 4. Idempotency and side effects
- Can this step run twice safely? Retries and replays will make it run twice.
- External side effects (sending messages, posting, payments) need an idempotency key and an intent/done record, and must never be blindly replayed.

### 5. Security boundaries
- No API key, token, or `.env` content in logs, error messages, transcripts, saved commands, or anything the model can read.
- The sandbox gets no secrets. Environment passed to commands is an allowlist, not a blocklist.
- Paths from the model are confined to the sandbox root (check `..` and symlinks).
- Model output is untrusted input everywhere it flows.

### 6. Unbounded growth (always-on specific)
- Does anything grow without limit over days: conversation history, logs, processes, disk, memory, open files?
- Is there a cap, rotation, or compaction for each?

### 7. Cost
- Is every model call counted against `DAILY_BUDGET_USD`? What stops a runaway loop (max steps, max tokens, budget)?
- Is prompt caching used where the prefix repeats?

### 8. Concurrency
- Can two events for the same agent run at once? What prevents double processing (lease, lock, unique constraint)?
- Any shared mutable state across threads or processes?

### 9. Tests
- Do tests cover the failure paths, not just the happy path?
- Do tests run offline (fake LLM, no real API calls) and deterministically?

### 10. General rules
- Persisted model outputs are bound to the harness version: a prompt or tool change can invalidate stored history.
- Classify each error as transient or permanent before retrying; retrying a permanent error only repeats it.
- Verify the outcome, not just the action (for example, the service stopped, not only its wrapper process was killed).

## Reviewer prompt

Paste this to the reviewing agent, with the stage name and the commit range:

```
Review the changes in <commit range> for <stage>. Follow REVIEW.md.
1. For each checklist category that applies, state: covered (name the test), not covered, or not applicable.
2. List the 5 most likely ways this code fails in a long-running production service, ranked by likelihood.
3. For the top 2, write and run a short experiment or test that tries to trigger them. Report the actual output, not a prediction.
4. Do not modify source files; put proposed fixes in your report as diffs.
Output: a findings table (severity, file:line, issue, evidence) followed by the experiments you ran.
```

## Log of findings

Record each real bug found in review here, so the checklist grows from evidence.

| Date | Stage | Category | Finding | Found by |
|---|---|---|---|---|
| 2026-12-03 | 1 | Resource lifecycle | `subprocess.run(shell=True, timeout=...)` kills only `/bin/sh`; grandchildren survive as orphans. Fix: `start_new_session=True` + `os.killpg`. | Experiment (`sleep 100 \| cat`, `ps` showed survivor) |
| 2026-12-03 | 1 | Security boundaries | Env scrubbing doesn't stop `cat ../.env` from the workspace; env filter was a blocklist. Fix: allowlist env; real isolation in stage 3 (Docker). | Code reading |
| 2026-12-07 | Security audit | Security boundaries | DockerSandbox file tools checked `resolve()` and then opened the path by name. A container process swapping a workspace directory for a symlink in between made the host read or write any file (e.g. `.env`). Fix: open each component relative to a directory fd with `O_NOFOLLOW` and follow symlinks by hand. | Experiment (in-container rename/symlink loop; host read a file outside the workspace within 1-178 tries) |
