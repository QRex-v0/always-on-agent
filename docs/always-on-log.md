# Always-on log

Goal: the agent acts without being asked (schedules, external triggers) and reaches the user on Telegram.
Times are local (PST). Newest phase last.

## Phase 0: exploration (16:24)

- Read the worker, loop, db, budget, web app, CLI. Every tool today is a sandbox tool (`kind='env'`), and the
  observer writes `action_log` rows keyed `{event}:{step}:{tool_use_id}`. The `tool_use_id` changes when a retry
  calls the model again, so that key cannot stop a notification from being sent twice.
- Plan:
  - Host tools (run by the worker, not the sandbox): `notify`, `fetch`, `schedule_create/list/delete`.
    `loop.run` takes them as an extra list; `agent run` (no database) does not get them.
  - `notify` is `kind='external'`, keyed `notify:{event}:{n}` (the n-th notify of the turn). A retry that
    reaches the same n finds the earlier row and does not send again.
  - Telegram: `agent telegram run` long-polls `getUpdates`; offset kept in PostgreSQL and advanced in the same
    transaction that enqueues the event. Replies go through a `telegram_outbox` row written in the same
    transaction that completes the turn, then sent at most once.
  - Scheduler: a thread in every worker process; `schedules ... FOR UPDATE SKIP LOCKED` plus a unique
    `(schedule_id, due_at)` row in `schedule_runs`.
  - `fetch`: stdlib `http.client`, resolve then connect to the checked IP (no second DNS lookup), manual redirects.
- `ALLOWED_EMAILS` is empty in `.env` (checked by count only), so the demo runs on the dev database
  (`agent dev`, user `dev@localhost`), where the web Activity view can be opened too.

## Phase 1: Telegram channel + host-tool plumbing (16:25-16:35)

- `agent/telegram.py`: `TelegramClient` (stdlib urllib; the token is in every URL, so errors never include it),
  link codes (8 chars, 10 min, only the sha256 is stored), `handle_update`, `poll_once`, `run_poller`
  (session advisory lock: one poller per database), and the outbox sender.
- Only private chats that are linked are served. Unlinked chats, groups, and non-message updates are dropped
  with no reply, and the offset still moves past them.
- Telegram messages go through the same per-user rate limit and budget check as the web app. Over budget, the
  user gets the reason and no turn runs.
- Outbox: the answer row is inserted inside `complete_event`'s transaction (new `also=` hook), so it exists
  exactly when the turn is done. Sending marks the row `sending` first. A row stuck in `sending` for 2 min becomes
  `unknown` and is not resent (at most once). Network failures go back to `pending` with a growing wait
  (30 s x attempts, 10 attempts).
- Stuck: the first version retried a failed send three times inside one `deliver_pending` call, so a single
  outage used up every attempt in milliseconds. A test caught it; fixed with the wait above.
- `loop.HostTool` + `loop.run(host_tools=...)`; `agent run` passes none, so the CLI tool set is unchanged.
- CLI: `agent telegram link [--user EMAIL] [--dev]`, `agent telegram run [--dev]`; `agent dev` also starts the
  poller when `TELEGRAM_BOT_TOKEN` is set, and sets `AGENT_DEV_MODE=1` for its children.

## Phase 2: notify (16:35-16:37, commit fb3b85e 16:36:57)

- `kind='external'`, idempotency key `notify:{event_id}:{n}` (n-th notify of the turn). `db.log_external_intent`:
  - key free: this call sends;
  - key held by a `done` or `intent` row: the call gets its own row with no key and does not send ("already done"
    or "may or may not have happened; not repeated");
  - key held by a `failed` row: the key moves to the new row, which sends.
- Rate limit: at most `NOTIFY_PER_HOUR` (10) per user across all their conversations. The count and the send run
  under a per-user advisory lock, and the row is marked `done` inside that lock.
- Tests: `tests/test_telegram.py` (7), `tests/test_notify.py` (5). Full suite without Firecracker: 151 passed.

## Phase 3: schedules (16:37-16:39; code written in phase 1, tests here; commit 0ae86e5 16:38:37)

- `agent/schedules.py`: a 5-field cron parser (numbers, names, ranges, steps, lists; standard day-of-month OR
  day-of-week rule) and fixed intervals. `create` enforces exactly one of cron/interval, a minimum of 15 min
  (5 min when `AGENT_DEV_MODE=1`), checked for cron as the shortest gap over the next 8 days, and at most 10
  live schedules per user. The count runs under a per-user advisory lock (a test with 4 threads x 5 creates ends
  with exactly 10).
- `tick`: `SELECT ... FOR UPDATE SKIP LOCKED` on due rows, then `INSERT INTO schedule_runs ... ON CONFLICT
  (schedule_id, due_at) DO NOTHING`. Only the inserting worker enqueues. Missed due times fire once, then
  `next_due_at` jumps to the first slot after now, in phase. A due time whose previous run is still open is
  recorded as `skipped_busy`.
- Over budget: the run is recorded as `skipped_budget`, and a `budget_notices (owner, day)` row makes the Telegram
  notice go out once per user per budget day. A scheduled turn that runs out of budget mid-turn uses the same
  notice.
- Scheduled payloads say the answer is not sent; only `notify` reaches the user. The worker sends answers only for
  events with `reply_chat_id` (Telegram messages).
- Tools: `schedule_create` (default `conversation='new'`, a dedicated conversation, so the check's history does not
  grow the Telegram chat's context), `schedule_list`, `schedule_delete`. Create and delete are `external`
  (at most once per turn position), like notify.
- Every `agent worker --loop` process starts a scheduler thread (tick every 20 s).
- Tests: `tests/test_schedules.py` (21). Exactly-once: 30 due schedules, 2 threads with their own connections
  ticking 3 at a time behind a barrier; result 30 runs, 30 events, both threads fired some. A second test runs
  the real `run_scheduler` loop twice. Each was run 3 times.

## Phase 4: fetch (16:39-16:41, commit eed4f46 16:41:05)

- `agent/fetch.py` uses only the stdlib `http.client`. Each hop: http/https only, no credentials, host on
  `FETCH_ALLOWED_DOMAINS` (subdomains included), resolve, refuse if any address is not public
  (`ip.is_global` and not multicast, IPv4-mapped/6to4/Teredo unwrapped), then connect to the address that was
  checked, with the hostname kept for `Host`, SNI, and certificate checks. A DNS answer that changes between the
  check and the connect therefore has no effect. Redirects are followed by hand (5 max), and every hop is
  re-checked.
- One overall deadline (10 s), body capped at 2 MB (marked `truncated`), text types only. HTML goes through
  `html.parser`: script/style/head dropped, block tags become line breaks, title kept. The output header carries
  `sha256_16` of the text, so a change check can compare one line.
- `kind='env'` (read-only, safe to repeat on retry).
- Stuck: the first real HTTPS fetch failed with `CERTIFICATE_VERIFY_FAILED`. uv's standalone Python on macOS has
  no system CA store, and the Telegram client (urllib) had the same problem. Both now use certifi's bundle;
  certifi was already in the lock file through httpx and is now a direct dependency.
- Checked against the real network: `https://example.com/` and `http://example.com/` (200, 174 chars); bot
  `getMe` works.
- Tests: `tests/test_fetch.py` (30): refuses 127.0.0.1, localhost (real resolver), 10.x, 169.254.169.254,
  ::1, ::ffff:127.0.0.1, 100.64/10, a public name that resolves to 10.1.2.3, a name with one public and one
  loopback answer, and redirects into 169.254.169.254, into a private-resolving name, into 127.0.0.1:5432, and
  off the allowlist. Real sockets against a local server (loopback allowed only through the test's injected
  check): Host header, byte cap, 0.5 s timeout.

## Phase 5: web Activity view (16:41-16:44, commit 5f84350 16:44:15)

- `GET /api/activity` returns the user's schedules and a timeline for the last 7 days, newest first:
  - scheduled runs, with status (done / failed / skipped: over budget / skipped: previous run still going) and the
    agent's final answer;
  - fetches (URL, HTTP status, chars, hash, or the refusal);
  - notifications (the message, or why it was not sent);
  - Telegram replies and notices.
  Replayed notify rows (retries that did not send) are hidden.
- `POST /api/schedules/{id}/delete` is owner-scoped and same-origin checked, like the other writes.
- UI: an "Activity" link in the sidebar opens `#/activity`, a two-column view with schedule cards, Delete buttons
  (with a confirm dialog), and timeline cards linking to their conversation. It refreshes from the existing SSE
  stream (debounced), so a scheduled run that finishes while the page is open appears without a reload.
- Tests: `tests/test_activity.py` (3): API scoping (Bob sees none of Alice's items), delete refused for another
  user (404) and cross-origin (403), and a Playwright run of the page. That run seeds a real scheduled turn
  through the worker (fetch + notify), opens the page, fires a second "unchanged" run while it is open (the run
  appears live, with no new notification), deletes the schedule through the dialog, and follows
  "Open conversation" back to the chat. Screenshots at 1024 px and 390 px (phone; no horizontal scroll) were
  checked by eye.

## Phase 6: live demo over Telegram (18:51-19:20)

Setup: `FETCH_ALLOWED_DOMAINS=trycloudflare.com uv run agent dev` (dev database, `AGENT_DEV_MODE=1`, so 5-minute
schedules are allowed; web app, Docker worker, and Telegram poller). The test page is a local
`python -m http.server` on 127.0.0.1:8799 serving only `/tmp/aoa-demo-page/`, made public through a Cloudflare
quick tunnel (no account). The SSRF guard was not loosened: the worker fetched the public tunnel address.
The first tunnel request failed with HTTP 429 from Cloudflare; a retry 15 s later worked.

| Time     | What happened |
|----------|---------------|
| 18:53:19 | `agent telegram link --dev` printed a one-time code |
| 18:55:03 | Requests for `/.env`, `/agent/config.py`, `/NOTES.md` through the tunnel; all 404, because only the demo directory was served. **Correction:** I first logged these as internet scanners. They were the monitor's own checks that the tunnel exposed nothing but the demo page |
| 18:58:25 | User sent the code; chat linked, confirmation sent 18:58:26 |
| 18:58:46 | User: "every 5 minutes, check <tunnel URL> and tell me only if it changed" → event 8 (Telegram) |
| 18:59:00 | Turn done in 3 model calls; the agent created schedule #1 (every 5 min, its own conversation, baseline hash 02d130522ee13c1d in the task text); reply delivered on Telegram |
| 19:04:11 | Run 1 (due 19:03:55): fetch, hash unchanged, no notify; done 19:04:17 |
| 19:09:11 | Run 2: unchanged, no notify; done 19:09:18 |
| 19:09:20 | Page changed: "Status: degraded performance in the EU region / Version: 2" |
| 19:10:34 | `getUpdates` connection reset by peer; the poller retried after 1 s |
| 19:14:11 | Run 3: fetch, new hash e6e66306a871df92 |
| 19:14:20 | notify sent ("The watched status page changed. Baseline: … Now: …"), Telegram message_id 1227: **5 min 0 s after the change, within one interval** |
| 19:19:12 | Run 4: same hash as the one stored in the sandbox, no notify; done 19:19:18 |
| 19:19:49 | Schedule deleted through the web Activity view (Playwright click + confirm), so the demo stops spending; screenshot in `docs/img/always-on-activity.png` |
| 19:20:16 | Quick tunnel stopped. **Correction:** the dev stack and page server were *not* stopped here. I killed only the bash wrappers, and `uv run agent dev` (web :8788, worker, Telegram poller) and `uv run python -m http.server` (:8799) had been reparented to launchd and kept running |
| 19:26:21 | Found by the monitor. Stopped both trees by process group with SIGTERM: pgid 3309 (`uv` 3311, page server 3312), pgid 3419 (`uv` 3421, `agent dev` 3422), and the children `agent dev` puts in their own groups: web 3424, worker 3425, poller 3426. All exited on SIGTERM; none needed SIGKILL. The launchd jobs (`com.always-on-agent.web` 90835, `com.always-on-agent.worker` 90861) were not touched |

Numbers from the dev database:
- Telegram turn: $0.0242, 3 model calls.
- Scheduled runs: $0.0120, $0.0151, $0.0297 (the run that notified), and $0.0222. Each took 6-13 s, with 2-3 model
  calls and a sandbox wake of about 300 ms (create 364 ms the first time, then start).
- Notifications sent: 1 (`action_log` rows with tool `notify`, status `done`, and an idempotency key).
- Telegram outbox: link confirmation and one answer only. Scheduled answers were not sent.
- Due time to claim: about 17 s, because the scheduler ticks every 20 s.

Observations:
- The model wrote its change-tracking plan into the schedule task, keeping the hash in the scheduled
  conversation's own sandbox (`/workspace/.watch/last_hash`). Run 4 read the hash that run 3 stored.
- Each scheduled run costs 1-3 cents with history included. The scheduled conversation's history grows every
  run, so a long-running watch needs context compaction (BACKLOG).
Cleanup check after the correction:
- `lsof -nP -iTCP -sTCP:LISTEN`: 8799 and 8788 no longer listen; 8787 (launchd web) still does. The only
  `cloudflared` left is an unrelated, long-running one (another project's config), so the quick tunnel was gone.
- `pgrep -fl agent`, filtered to this project: only the launchd web (90835) and worker (90861) remain.
- Telegram: `getWebhookInfo` shows no webhook and 0 pending updates. Three `getUpdates` long polls (8 s each)
  each held for the full timeout with HTTP 200 and no 409 Conflict, so no other process is polling the bot.
- While the stray stack ran (19:20 to cleanup), the dev events table shows no new work: all 12 events `done`,
  the last Telegram event at 18:58:46, and the schedule was already deleted, so it spent nothing. It would
  still have answered the linked chat during that window.
- Lesson: `agent dev` starts its children in their own process groups, so stopping a demo means killing the
  process trees by PID or process group and then checking with `lsof` and `pgrep`, not killing the launcher's shell.

## Phase 7: schedule changes need the user's approval (19:27-19:35)

- `schedule_create` and `schedule_delete` no longer change anything. They check the request (interval, cron,
  limits, ownership) and file a row in `schedule_requests`, and the turn goes on. The model is told the change is
  not active. The owner's linked chat gets a message with the task text, interval or cron, target conversation,
  and the conversation and source (Telegram, web, scheduled run) of the turn that asked, plus Approve / Reject
  inline buttons.
- Approval: the poller now also takes `callback_query` updates (`agent/approvals.py`). A press counts only from a
  private chat that is linked, belongs to the request's owner, and is the chat the request was sent to; the button
  data also carries a random per-request token. Presses from unlinked chats are dropped without even an answer.
  Approve applies the change in the same transaction that advances the update offset, so a replayed update
  cannot apply it twice; the request row is locked, and a second press says "Already approved."
- Expiry: 24 h. The scheduler marks unanswered requests `expired` and tells the user. A press after
  `expires_at` marks the request expired even if the sweep has not run yet, so an expired request never applies.
- Limits: at most 5 pending requests per user, so a turn cannot flood the chat with approval messages. A user with
  no linked chat gets an error and no request.
- Taint: `events.tainted_domains`. A fetch adds the requested host before the request (an error message can carry
  server-chosen text, such as a redirect target) and the final host after redirects. A turn also starts tainted
  with the hosts of fetch calls in its history and of earlier done turns in the same conversation, because those
  results are still in its context. Approval messages for a tainted turn say
  "Warning: requested in a turn that read untrusted content: <domains>".
- Kept direct: deleting from the web Activity view, which the signed-in user does themselves.
- Tests: `tests/test_approvals.py` (11): not active until approved (and a double press creates one schedule),
  reject, presses from unlinked or other users' chats, forged token or group chat ignored, a late press on an
  expired request, the 24 h sweep, delete needs approval, taint domains in the message (and carried to the next
  turn), another conversation's taint not counted, no linked chat, pending cap, and a retried turn files once.
  I checked that the tests catch broken guards: with the unlinked-chat check, the owner/chat check, or the expiry
  check removed, or with the change applied at filing time, the matching test fails. Full suite: 216 passed,
  14 skipped (Firecracker excluded).
- Not done: the Activity view does not list pending requests yet, and there was no live Telegram check of the
  buttons (FakeTelegram only).

## Phase 8: delivery policy per external action (monitor ALERT, 19:40-19:49)

The case: `notify` was delivered by Telegram, the response timed out, and the turn was retried. The timeout was
logged as a failed send, and `log_external_intent` hands the key of a failed row to the next attempt, so the
retried turn sent the message again. The outbox had the same gap: a timed-out send went back to `pending` and was
retried up to 10 times.

Fix:
- `TelegramError.ambiguous` separates "Telegram did not act" (connection refused, DNS, TLS, HTTP 4xx) from "it may
  have arrived" (timeouts, resets, HTTP 5xx, an unreadable reply). A sender that died mid-send (a row left in
  `sending`) is ambiguous too.
- `agent/delivery.py` holds the registry: action type -> policy, a read-only mapping in code. The model only
  chooses tool arguments, and no tool takes a policy argument. An action type that is not listed is
  `at_most_once`. The policy is copied onto the outbox row when it is queued.
- `notify` no longer sends directly. It queues an outbox row keyed `notify:{event}:{n}`, so a retried turn never
  queues a second row, and sends it at once. The outbox sender is now the only place that sends, and it applies
  the policy. Definite failures are retried with backoff under every policy.
- `unknown` rows are listed in the Activity view under "Needs your check", with "It arrived" and "It did not"
  buttons (`telegram_outbox.resolution`). Neither button resends.

| Action type (outbox kind) | Policy | After an ambiguous outcome |
|---|---|---|
| `notify` | at_least_once | sent once more; every copy starts with `#<outbox id>` |
| `answer` (reply to a Telegram message) | at_most_once | `unknown`, shown in Activity |
| `error` (turn failed) | at_most_once | `unknown`, shown in Activity |
| `approval` (schedule change request) | at_most_once | `unknown`; if lost, the request expires and nothing changes |
| `link`, `budget`, `info` | at_most_once | `unknown`, shown in Activity |
| anything not listed | at_most_once (default) | `unknown`, shown in Activity |

`schedule_create` and `schedule_delete` are external too, but they only write to the database in one
transaction, so their outcome is never ambiguous. Their approval message goes through the outbox as `approval`.

Tests (`tests/test_delivery.py`, 12):
- The monitor's case under `at_least_once` produces exactly two copies, both `#1 The page changed`, and no third
  send after the turn retry and later outbox passes.
- Under `at_most_once`, it produces one copy, the row becomes `unknown`, the model is told, and the row is listed
  in Activity until resolved. Nothing is resent.
- A crash mid-send follows each row's policy.
- An undeclared type behaves as `at_most_once`: no prefix, not resent, listed.
- The model cannot change a policy. No tool schema has such a field, an extra `delivery_policy` argument is
  ignored, and assigning to the registry raises `TypeError`.
- 7 cases check how `TelegramClient` classifies errors.

I checked that the tests catch broken code. Treating ambiguous errors as definite (the old behavior) fails 3 tests;
defaulting undeclared types to `at_least_once` fails 1; dropping the `#id` fails 3. A new Playwright test resolves
an unknown delivery in the page, and checks that another user gets 404 and a bad value gets 422. Full suite:
229 passed, 14 skipped.

## Phase 9: link-code guess cap (19:50)

- An unlinked chat that sends 5 wrong codes in an hour (`telegram.LINK_GUESSES_PER_HOUR`) is not checked again
  until the oldest guess is an hour old. While it is capped, even the right code is not checked: it stays unused
  and the chat gets no reply. Guesses are counted under a per-chat advisory lock in `telegram_link_failures`, and
  rows older than a day are pruned. Plain text that is not shaped like a code is not counted.
- Codes are already 8 characters from a 32-letter alphabet (about 10^12) and live 10 minutes, so the cap is
  defense in depth. It is per chat, as asked. Many chats guessing at once are not capped together.
- Tests (2 new in `tests/test_telegram.py`): after 5 wrong codes the right code is ignored and stays usable; another
  chat can still link with it; plain text does not count; an hour later the capped chat can link. With the cap check
  removed, the first test fails.

## Phase 10: scheduled runs know what they can see (19:52)

- The case: the model in the Telegram conversation saves a baseline file, then creates a schedule with the
  default `conversation='new'`. The runs use the new conversation's own sandbox, so the file is not there.
- `schedules.environment_note` adds lines to the Environment block of scheduled runs only. They name the
  conversation and sandbox the run uses, say the working directory holds only that conversation's files, and say
  where the schedule was created. If that was another conversation, its files and sandbox are not visible, and the
  model is told not to look for them. The note has no due time, so it is identical on every run of a schedule and
  the prompt prefix stays cacheable.
- The `schedule_create` description now says the same before the schedule exists: with 'new', put everything a run
  needs in the task.
- Test: `test_scheduled_run_is_told_what_it_can_see` covers a schedule in another conversation, one in the creating
  conversation, and an ordinary turn (no note).

## Phase 11: pending approvals in the Activity view (19:55)

- "Waiting for your approval" lists pending, unexpired requests: create or delete, interval, task, target
  conversation (or "a new conversation"), expiry, a link to the conversation that asked, and the untrusted-content
  warning with its domains. It is view-only. Approving stays in the linked Telegram chat, as required.
- Answered requests (approved, rejected, expired, failed) move to the timeline as "Approval" items. A decision
  sends a progress notification, so an open page updates without a reload.
- Tests: a new Playwright test shows a pending request with its taint, leaves out an expired one, scopes the list
  to its owner, and checks that the list empties live and the timeline gains the rejection after a Reject press.
  Screenshot: `docs/img/always-on-approvals.png`.

## Phase 12: live approval check over Telegram (19:58-20:06, dev stack on 1c83a72)

- First try (event 13) failed on every turn with HTTP 400. Old `thinking` blocks in the conversation history
  carried signatures tied to an earlier tool list, and the API rejected them. Fix `1c83a72`: the loop drops
  `thinking` and `redacted_thinking` blocks before resending history. The retry ran cleanly.
- Approve: event 14 asked for "every 15 min, new conversation, fetch example.com and notify on change". The tool
  filed request #1 and did not create anything. The request was marked tainted by the trycloudflare.com domain
  fetched earlier in that conversation, and the approval message showed the warning. After the Approve press at
  20:03:20, request #1 became `approved`, schedule #2 was created, and Telegram got "Approved request #1: created
  schedule #2 (every 15 min), first run 2026-12-05 20:18 PST."
- Reject: event 16 asked to delete schedule #2. The tool filed request #2 and said in its answer that the schedule
  was not deleted yet. After the Reject press at 20:05:35, request #2 became `rejected` ("rejected by the user"),
  schedule #2 was still active, and Telegram got "Rejected request #2. Nothing changed."
- A second tap on the same message (update 306364802) was ignored and did not change any decision. The only side
  effect was a logged warning: `editMessageReplyMarkup` answered "message is not modified" because the buttons
  were already gone. This is harmless.
- Cleanup: schedule #2 was deleted by hand afterwards (20:06) before its first run. It had no runs.

## Phase 13: restart the launchd services on the new code (20:06)

- `launchctl kickstart -k` on `com.always-on-agent.web` and `com.always-on-agent.worker`. The old PIDs were 90835
  (web) and 90861 (worker), started 15:48. The new PIDs are 14637 (web) and 14639 (worker), both started
  20:06:32, after commit 5d04a90 (20:06:21).
- Web: listening on 127.0.0.1:8787, and `GET /healthz` returns 200. `GET /` returns 503 "sign-in not configured"
  (missing PUBLIC_HOSTNAME, CF_ACCESS_TEAM_DOMAIN, CF_ACCESS_AUD, ALLOWED_EMAILS). This is not new: the
  15:48 process logged the same error. The launchd service has no Cloudflare Access settings yet.
- Worker: logged "startup: processed 0 event(s)" and is polling. Logs are in `~/Library/Logs/AlwaysOnAgent/`.

## Phase 14: transient vs permanent errors (worker 20:25, Telegram sender 21:20)

- Worker (`48d76b8`): `worker.is_transient` decides whether a failed turn is retried. Transient errors are
  timeouts, connection errors, 429, 5xx, 529 overloaded (also when sent mid-stream with status 200; the body names
  the type), database connection errors, sandbox (Docker/Firecracker) errors, and a lost lease. Anything else, such
  as a 400 invalid request or a bug, fails the event on attempt 1 with the error stored and stop reason `error`.
  The Telegram sender is told that retrying would not fix it. Event 13's 400 would now have failed once instead
  of three times.
- Telegram sender (monitor low finding, `822629a`): `TelegramError.permanent` is set for HTTP 4xx other than 429
  (400 chat not found, 403 bot blocked). The outbox marks such a row `failed` at once with the error
  "not retried (permanent): ...". Definite transient failures (429, refused, DNS) still back off for up to 10
  attempts, and ambiguous ones still follow the row's delivery policy.
- Tests: 13 worker cases (9 transient retried and then done, 4 permanent failed on attempt 1), 2 more client
  classification cases (403, 429), and 2 outbox tests (403 stops at once and is never resent; 429 is retried and
  then sent). Full suite: 251 passed, 14 skipped.
