"""Event worker: one event = one agent turn, with all state in PostgreSQL."""

import logging
import json
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anthropic
import psycopg

from agent import budget, config, db, loop, schedules, telegram, tools
from agent.budget import BudgetExceededError
from agent.firecracker import FirecrackerError
from agent.llm import LLM
from agent.loop import HostTool, StepInfo
from agent.sandbox import DockerError, DockerSandbox, Sandbox

log = logging.getLogger(__name__)

POLL_INTERVAL_S = 30.0
# Text deltas are batched into one notification per this many chars or seconds, whichever comes first.
DELTA_FLUSH_CHARS = 200
DELTA_FLUSH_S = 0.15

# Either one sandbox shared by every conversation, or a factory that builds one per conversation ID.
SandboxSource = Sandbox | Callable[[str], Sandbox]


class ActionLogObserver:
    """Records every model call in llm_calls, every tool call in action_log
    (intent before, result after), keeps the lease alive, enforces the daily
    budgets before each model call, and announces each change on PROGRESS_CHANNEL."""

    def __init__(
        self,
        conn: psycopg.Connection,
        event: dict[str, Any],
        lease_s: float,
        ctx: tools.ToolContext | None = None,
        host_tools: list[HostTool] | None = None,
    ) -> None:
        self._conn = conn
        self._event = event
        self._lease_s = lease_s
        self._ctx = ctx or tools.ToolContext(conn, event)
        self._kinds = {t.name: t.kind for t in host_tools or []}
        self._action_ids = self._ctx.action_ids
        self._delta_step = 0
        self._delta_buf: list[str] = []
        self._delta_chars = 0
        self._delta_flushed_at = 0.0

    def _notify(self, kind: str, **extra: Any) -> None:
        _notify(self._conn, self._event, kind, **extra)

    def reserve_model_call(self, step_no, llm, system, messages, tools) -> None:
        db.renew_lease(self._conn, self._event, self._lease_s)
        budget.check_before_model_call(self._conn, self._event["conversation_id"])
        if bound := getattr(llm, "token_bound", None):
            inputs, outputs = bound(system, messages, tools)
        else:
            inputs, outputs = len(json.dumps([system, messages, tools]).encode()) + 256, 4096
        self._reservation = budget.reserve_call(
            self._conn, self._event, step_no, getattr(llm, "model", config.AGENT_MODEL),
            inputs, outputs, self._lease_s,
        )

    def on_step(self, step_no: int) -> None:
        self._notify("step", step=step_no)

    def on_text_delta(self, step_no: int, text: str) -> None:
        if step_no != self._delta_step:
            self._delta_step, self._delta_buf, self._delta_chars = step_no, [], 0
        self._delta_buf.append(text)
        self._delta_chars += len(text)
        now = time.monotonic()
        if self._delta_chars >= DELTA_FLUSH_CHARS or now - self._delta_flushed_at >= DELTA_FLUSH_S:
            self._flush_deltas(now)

    def _flush_deltas(self, now: float) -> None:
        text = "".join(self._delta_buf)
        self._delta_buf, self._delta_chars, self._delta_flushed_at = [], 0, now
        for i in range(0, len(text), db.MAX_NOTIFY_TEXT_CHARS):
            self._notify("delta", step=self._delta_step, text=text[i : i + db.MAX_NOTIFY_TEXT_CHARS])

    def after_model_call(self, step: StepInfo) -> None:
        # The full text is in the llm_calls row below, so unsent deltas can be dropped.
        self._delta_buf, self._delta_chars = [], 0
        text = "\n".join(step.model_output["text"]) or None
        self._conn.execute(
            """UPDATE llm_calls SET model = %s, stop_reason = %s, input_tokens = %s,
               output_tokens = %s, cache_creation_input_tokens = %s, cache_read_input_tokens = %s,
               latency_ms = %s, text = %s, cost_usd = %s, reserved = false WHERE id = %s""",
            (step.model, step.model_output["stop_reason"], step.input_tokens, step.output_tokens,
             step.cache_creation_input_tokens, step.cache_read_input_tokens, step.latency_ms,
             text, budget.call_cost_usd(
                step.input_tokens,
                step.output_tokens,
                step.cache_creation_input_tokens,
                step.cache_read_input_tokens,
             ), self._reservation),
        )
        self._notify("model", step=step.step_no)

    def before_tool(self, step: StepInfo, tool_use_id: str, name: str, args: dict[str, Any]) -> None:
        db.renew_lease(self._conn, self._event, self._lease_s)
        if self._kinds.get(name) == "external":
            # Keyed by position in the turn, not tool_use_id, which a retry's new model call changes.
            n = self._ctx.external_calls[name] = self._ctx.external_calls.get(name, 0) + 1
            action_id, prior = db.log_external_intent(
                self._conn,
                event_id=self._event["id"],
                step_no=step.step_no,
                tool=name,
                args=args,
                model_output=step.model_output,
                idem_key=f"{name}:{self._event['id']}:{n}",
                attempt=self._event["attempts"],
            )
            if prior is not None:
                self._ctx.replays[tool_use_id] = prior
            self._action_ids[tool_use_id] = action_id
        else:
            self._action_ids[tool_use_id] = db.log_intent(
                self._conn,
                event_id=self._event["id"],
                step_no=step.step_no,
                kind="env",
                tool=name,
                args=args,
                model_output=step.model_output,
                idem_key=f"{self._event['id']}:{step.step_no}:{tool_use_id}",
                attempt=self._event["attempts"],
            )
        self._notify("tool_start", step=step.step_no)

    def after_tool(self, step: StepInfo, result: dict[str, Any]) -> None:
        db.log_result(
            self._conn,
            self._action_ids[result["tool_use_id"]],
            status="failed" if result["is_error"] else "done",
            result=result["output"],
            exec_ms=result["exec_ms"],
            wall_ms=result["wall_ms"],
        )
        self._notify("tool_end", step=step.step_no)


def process_one(
    conn: psycopg.Connection,
    sandbox: SandboxSource,
    llm: LLM,
    *,
    lease_s: float = db.DEFAULT_LEASE_S,
    max_steps: int = 20,
    runs_dir: Path | None = None,
    hibernate_mode: str | None = None,
    telegram_api: telegram.TelegramAPI | None = None,
) -> dict[str, Any] | None:
    """Claim one event and run its turn. Returns the claimed event, or None if there was nothing to do.

    A sandbox with ensure_running()/hibernate() (DockerSandbox) is woken before the
    turn and put back to sleep after it, whether the turn succeeded or not.
    """
    for event_id in db.fail_exhausted(conn):
        log.warning("event %s failed: lease expired after %s attempts", event_id, db.MAX_ATTEMPTS)

    event = db.claim_event(conn, lease_s)
    if event is None:
        return None
    log.info("event %s (conversation %s) claimed, attempt %s", event["id"], event["conversation_id"], event["attempts"])
    _notify(conn, event, "claimed")

    turn_sandbox: Sandbox | None = None
    try:
        turn_sandbox = _sandbox_for(sandbox, event["conversation_id"])
        if hasattr(turn_sandbox, "ensure_running"):
            wake = turn_sandbox.ensure_running()
            db.record_wake(conn, event, wake.wake_ms, wake.kind)
            db.set_sandbox_state(conn, event["conversation_id"], "awake")
            _notify(conn, event, "wake")
            log.info("event %s sandbox %s in %s ms", event["id"], wake.kind, wake.wake_ms)
        history = db.load_history(conn, event["conversation_id"])
        ctx = tools.ToolContext(conn, event, telegram_api, history=history)
        host_tools = tools.build(ctx)
        result = loop.run(
            event["payload"],
            turn_sandbox,
            llm,
            max_steps=max_steps,
            runs_dir=runs_dir or loop.DEFAULT_RUNS_DIR,
            history=tools.replay_history(history),
            observer=ActionLogObserver(conn, event, lease_s, ctx, host_tools),
            host_tools=host_tools,
            environment_note=schedules.environment_note(conn, event),
        )
        answer = result.final_answer or f"(No answer: the turn stopped at {result.stop_reason}.)"
        db.complete_event(
            conn, event, result.new_messages, stop_reason=result.stop_reason,
            also=lambda c: _queue_reply(c, event, answer, "answer"),
        )
        _notify(conn, event, "done")
        _deliver_quietly(conn, telegram_api, event)
    except BudgetExceededError as exc:
        # Retrying cannot help until the budget day rolls over, so fail now.
        held = _fail_quietly(conn, event, str(exc), "budget")
        log.warning("event %s stopped: %s", event["id"], exc)
        if held:
            _notify(conn, event, "failed")
            _after_failure(conn, telegram_api, event, str(exc), budget_exceeded=True)
        return event
    except BaseException as exc:
        error = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, Exception) and not is_transient(exc):
            held = _fail_quietly(conn, event, error, "error")
            log.error("event %s attempt %s failed permanently, not retrying: %s", event["id"], event["attempts"], error)
            if held:
                _notify(conn, event, "failed")
                _after_failure(conn, telegram_api, event, "The agent hit an error on this message that retrying "
                               "would not fix, so it stopped.")
            return event
        # BaseException too: on Ctrl-C, hand the event back now instead of waiting for the lease.
        status = _release_quietly(conn, event, error)
        log.error("event %s attempt %s failed (%s): %s", event["id"], event["attempts"], status, error)
        if status in ("pending", "failed"):
            _notify(conn, event, "retry" if status == "pending" else "failed")
        if status == "failed":
            _after_failure(conn, telegram_api, event, "The agent hit an internal error on this message and gave up "
                           "after retrying.")
        if not isinstance(exc, Exception):
            raise
        return event
    finally:
        if _hibernate_quietly(turn_sandbox, hibernate_mode, event["id"]):
            _quietly(db.set_sandbox_state, conn, event["conversation_id"], "asleep")
            _quietly(_notify, conn, event, "sandbox")

    log.info("event %s done: %s steps, stop=%s", event["id"], result.steps, result.stop_reason)
    return event


def _queue_reply(conn: psycopg.Connection, event: dict[str, Any], text: str, kind: str) -> None:
    """Queue the turn's reply for the Telegram chat it came from (Telegram events only)."""
    if event.get("reply_chat_id") is None:
        return
    telegram.queue_message(
        conn, event["reply_chat_id"], text, kind=kind, owner_email=budget.conversation_owner(conn, event["conversation_id"]),
        event_id=event["id"], idem_key=f"answer:{event['id']}",
    )


def _deliver_quietly(conn: psycopg.Connection, api: telegram.TelegramAPI | None, event: dict[str, Any]) -> None:
    if api is None or (event.get("reply_chat_id") is None and event.get("source") != "schedule"):
        return
    try:
        telegram.deliver_pending(conn, api)
    except (psycopg.Error, telegram.TelegramError) as exc:
        # The row stays queued; the Telegram poller and the scheduler retry it.
        log.error("event %s: Telegram delivery failed: %s: %s", event["id"], type(exc).__name__, exc)


def _after_failure(
    conn: psycopg.Connection, api: telegram.TelegramAPI | None, event: dict[str, Any], message: str,
    budget_exceeded: bool = False,
) -> None:
    """Tell the user a turn they care about failed: the Telegram sender, or (over budget) a schedule's owner."""
    try:
        with conn.transaction():
            _queue_reply(conn, event, message, "error")
            if budget_exceeded and event.get("source") == "schedule":
                owner = budget.conversation_owner(conn, event["conversation_id"])
                if owner:
                    schedules.budget_notice(conn, owner, message)
    except psycopg.Error as exc:
        log.error("event %s: could not queue the failure notice: %s", event["id"], type(exc).__name__)
        return
    _deliver_quietly(conn, api, event)


def _notify(conn: psycopg.Connection, event: dict[str, Any], kind: str, **extra: Any) -> None:
    db.notify_progress(conn, event["conversation_id"], event["id"], kind, attempt=event["attempts"], **extra)


def _quietly(fn: Callable[..., Any], *args: Any) -> None:
    try:
        fn(*args)
    except psycopg.Error as exc:
        log.error("%s failed: %s: %s", getattr(fn, "__name__", fn), type(exc).__name__, exc)


def _fail_quietly(conn: psycopg.Connection, event: dict[str, Any], error: str, stop_reason: str) -> bool:
    try:
        return db.fail_event(conn, event, error, stop_reason)
    except psycopg.Error as db_exc:
        log.error("event %s: could not mark failed: %s", event["id"], type(db_exc).__name__)
        return False


def _sandbox_for(source: SandboxSource, conversation_id: str) -> Sandbox:
    # A class has an `exec` attribute too, so check for it before duck-typing.
    if isinstance(source, type) or (callable(source) and not hasattr(source, "exec")):
        return source(conversation_id)
    return source  # type: ignore[return-value]


def _hibernate_quietly(sandbox: Sandbox | None, mode: str | None, event_id: int) -> bool:
    """Put the sandbox to sleep. Returns True if it is now asleep."""
    if sandbox is None or not hasattr(sandbox, "hibernate"):
        return False
    try:
        sandbox.hibernate(mode)
    except Exception as exc:  # noqa: BLE001 - the turn's outcome is already recorded; a stuck container is not fatal
        log.error("event %s: sandbox hibernate failed: %s: %s", event_id, type(exc).__name__, exc)
        return False
    return (mode or config.SANDBOX_HIBERNATE) != "none"


def _release_quietly(conn: psycopg.Connection, event: dict[str, Any], error: str) -> str:
    try:
        status = db.release_failed(conn, event, error)
    except psycopg.Error as db_exc:
        # The lease will expire and the event will be re-claimed (or failed) anyway.
        return f"not released: {type(db_exc).__name__}"
    return status or "lease lost"


# Error types an SSE "error" event can carry that are worth retrying.
_TRANSIENT_API_ERROR_TYPES = frozenset({"overloaded_error", "api_error", "rate_limit_error"})


def is_transient(exc: BaseException) -> bool:
    """Whether running the turn again could succeed: timeouts, lost connections, 429, 5xx, overloaded.

    Anything else (400 invalid request, 401, 404, a bug in our code) fails the same way every time.
    """
    if isinstance(exc, (anthropic.APIConnectionError, TimeoutError, ConnectionError, subprocess.TimeoutExpired,
                        psycopg.OperationalError, DockerError, FirecrackerError, db.LeaseLostError)):
        return True
    if isinstance(exc, anthropic.APIStatusError):
        if exc.status_code == 429 or exc.status_code >= 500:
            return True
        # An error sent mid-stream carries the stream's 200 status; only the body names the error type.
        body = exc.body if isinstance(exc.body, dict) else {}
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        return error.get("type") in _TRANSIENT_API_ERROR_TYPES
    return False


def drain(conn: psycopg.Connection, sandbox: SandboxSource, llm: LLM, **kwargs: Any) -> int:
    processed = 0
    while process_one(conn, sandbox, llm, **kwargs) is not None:
        processed += 1
    return processed


def reap_idle_docker(conn: psycopg.Connection, sandbox_factory, idle_hours: int) -> int:
    """Reap a small batch after a drain, preserving workspaces and all database history."""
    candidates = conn.execute(
        """SELECT id FROM conversations WHERE last_activity_at < now() - make_interval(hours => %s)
           AND sandbox_cleaned_at IS NULL AND NOT EXISTS (
               SELECT FROM events WHERE conversation_id = conversations.id AND status IN ('pending', 'running'))
           ORDER BY last_activity_at LIMIT 16""",
        (idle_hours,),
    ).fetchall()
    removed = 0
    for candidate in candidates:
        cid = candidate["id"]
        with conn.transaction():
            row = conn.execute(
                """SELECT id FROM conversations WHERE id = %s AND sandbox_cleaned_at IS NULL
                   AND last_activity_at < now() - make_interval(hours => %s)
                   FOR UPDATE SKIP LOCKED""",
                (cid, idle_hours),
            ).fetchone()
            if not row or conn.execute(
                "SELECT 1 FROM events WHERE conversation_id = %s AND status IN ('pending', 'running') LIMIT 1",
                (cid,),
            ).fetchone():
                continue
            try:
                sandbox: DockerSandbox = sandbox_factory(cid)
                if not sandbox.remove_stopped():
                    continue
            except (DockerError, OSError, subprocess.TimeoutExpired):
                log.warning("idle Docker cleanup failed for conversation %s", cid)
                continue
            conn.execute(
                "UPDATE conversations SET sandbox_state = 'asleep', sandbox_cleaned_at = now() WHERE id = %s",
                (cid,),
            )
            db.notify_progress(conn, cid, None, "sandbox")
            removed += 1
    return removed


def run_forever(
    conn: psycopg.Connection,
    listen_conn: psycopg.Connection,
    sandbox: SandboxSource,
    llm: LLM,
    *,
    poll_interval_s: float = POLL_INTERVAL_S,
    stop: threading.Event | None = None,
    docker_idle_hours: int | None = None,
    **kwargs: Any,
) -> None:
    """Sleep on LISTEN until an event arrives (or the poll timeout fires), then drain the queue.

    Runs until `stop` is set (checked after each wake-up) or an exception escapes.
    """
    if not listen_conn.autocommit:
        raise ValueError("listen_conn must be in autocommit mode, or notifications wait for a commit")
    listen_conn.execute(f"LISTEN {db.NOTIFY_CHANNEL}")
    # LISTEN first, then drain: an event enqueued in between is either drained now or wakes us later.
    processed = drain(conn, sandbox, llm, **kwargs)
    last_cleanup = float("-inf")
    log.info("startup: processed %s event(s)", processed)
    while stop is None or not stop.is_set():
        if docker_idle_hours is not None and time.monotonic() - last_cleanup >= 60:
            reap_idle_docker(conn, sandbox, docker_idle_hours)
            last_cleanup = time.monotonic()
        notifications = list(listen_conn.notifies(timeout=poll_interval_s, stop_after=1))
        source = "notification" if notifications else "fallback poll"
        processed = drain(conn, sandbox, llm, **kwargs)
        log.info("wake-up from %s: processed %s event(s)", source, processed)
