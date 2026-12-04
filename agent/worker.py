"""Event worker: one event = one agent turn, with all state in PostgreSQL."""

import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg

from agent import db, loop
from agent.llm import LLM
from agent.loop import StepInfo
from agent.sandbox import Sandbox

log = logging.getLogger(__name__)

POLL_INTERVAL_S = 30.0

# Either one sandbox shared by every conversation, or a factory that builds one per conversation ID.
SandboxSource = Sandbox | Callable[[str], Sandbox]


class ActionLogObserver:
    """Records every model call in llm_calls, every tool call in action_log
    (intent before, result after), and keeps the lease alive."""

    def __init__(self, conn: psycopg.Connection, event: dict[str, Any], lease_s: float) -> None:
        self._conn = conn
        self._event = event
        self._lease_s = lease_s
        self._action_ids: dict[str, int] = {}

    def on_step(self, step_no: int) -> None:
        db.renew_lease(self._conn, self._event, self._lease_s)

    def after_model_call(self, step: StepInfo) -> None:
        db.log_llm_call(
            self._conn,
            event_id=self._event["id"],
            step_no=step.step_no,
            model=step.model,
            stop_reason=step.model_output["stop_reason"],
            input_tokens=step.input_tokens,
            output_tokens=step.output_tokens,
            cache_creation_input_tokens=step.cache_creation_input_tokens,
            cache_read_input_tokens=step.cache_read_input_tokens,
            latency_ms=step.latency_ms,
        )

    def before_tool(self, step: StepInfo, tool_use_id: str, name: str, args: dict[str, Any]) -> None:
        db.renew_lease(self._conn, self._event, self._lease_s)
        self._action_ids[tool_use_id] = db.log_intent(
            self._conn,
            event_id=self._event["id"],
            step_no=step.step_no,
            kind="env",  # every current tool acts only on the sandbox
            tool=name,
            args=args,
            model_output=step.model_output,
            idem_key=f"{self._event['id']}:{step.step_no}:{tool_use_id}",
        )

    def after_tool(self, step: StepInfo, result: dict[str, Any]) -> None:
        db.log_result(
            self._conn,
            self._action_ids[result["tool_use_id"]],
            status="failed" if result["is_error"] else "done",
            result=result["output"],
            exec_ms=result["exec_ms"],
            wall_ms=result["wall_ms"],
        )


def process_one(
    conn: psycopg.Connection,
    sandbox: SandboxSource,
    llm: LLM,
    *,
    lease_s: float = db.DEFAULT_LEASE_S,
    max_steps: int = 20,
    runs_dir: Path | None = None,
    hibernate_mode: str | None = None,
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

    turn_sandbox: Sandbox | None = None
    try:
        turn_sandbox = _sandbox_for(sandbox, event["conversation_id"])
        if hasattr(turn_sandbox, "ensure_running"):
            wake = turn_sandbox.ensure_running()
            db.record_wake(conn, event, wake.wake_ms, wake.kind)
            log.info("event %s sandbox %s in %s ms", event["id"], wake.kind, wake.wake_ms)
        history = db.load_history(conn, event["conversation_id"])
        result = loop.run(
            event["payload"],
            turn_sandbox,
            llm,
            max_steps=max_steps,
            runs_dir=runs_dir or loop.DEFAULT_RUNS_DIR,
            history=history,
            observer=ActionLogObserver(conn, event, lease_s),
        )
        db.complete_event(conn, event, result.new_messages)
    except BaseException as exc:
        # BaseException too: on Ctrl-C, hand the event back now instead of waiting for the lease.
        error = f"{type(exc).__name__}: {exc}"
        status = _release_quietly(conn, event, error)
        log.error("event %s attempt %s failed (%s): %s", event["id"], event["attempts"], status, error)
        if not isinstance(exc, Exception):
            raise
        return event
    finally:
        _hibernate_quietly(turn_sandbox, hibernate_mode, event["id"])

    log.info("event %s done: %s steps, stop=%s", event["id"], result.steps, result.stop_reason)
    return event


def _sandbox_for(source: SandboxSource, conversation_id: str) -> Sandbox:
    # A class has an `exec` attribute too, so check for it before duck-typing.
    if isinstance(source, type) or (callable(source) and not hasattr(source, "exec")):
        return source(conversation_id)
    return source  # type: ignore[return-value]


def _hibernate_quietly(sandbox: Sandbox | None, mode: str | None, event_id: int) -> None:
    if sandbox is None or not hasattr(sandbox, "hibernate"):
        return
    try:
        sandbox.hibernate(mode)
    except Exception as exc:  # noqa: BLE001 - the turn's outcome is already recorded; a stuck container is not fatal
        log.error("event %s: sandbox hibernate failed: %s: %s", event_id, type(exc).__name__, exc)


def _release_quietly(conn: psycopg.Connection, event: dict[str, Any], error: str) -> str:
    try:
        status = db.release_failed(conn, event, error)
    except psycopg.Error as db_exc:
        # The lease will expire and the event will be re-claimed (or failed) anyway.
        return f"not released: {type(db_exc).__name__}"
    return status or "lease lost"


def drain(conn: psycopg.Connection, sandbox: SandboxSource, llm: LLM, **kwargs: Any) -> int:
    processed = 0
    while process_one(conn, sandbox, llm, **kwargs) is not None:
        processed += 1
    return processed


def run_forever(
    conn: psycopg.Connection,
    listen_conn: psycopg.Connection,
    sandbox: SandboxSource,
    llm: LLM,
    *,
    poll_interval_s: float = POLL_INTERVAL_S,
    stop: threading.Event | None = None,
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
    log.info("startup: processed %s event(s)", processed)
    while stop is None or not stop.is_set():
        notifications = list(listen_conn.notifies(timeout=poll_interval_s, stop_after=1))
        source = "notification" if notifications else "fallback poll"
        processed = drain(conn, sandbox, llm, **kwargs)
        log.info("wake-up from %s: processed %s event(s)", source, processed)
