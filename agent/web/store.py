"""Database reads and writes for the web app. Every read is scoped to the signed-in owner."""

import re
import secrets
from datetime import datetime
from typing import Any

import psycopg

from agent import budget, db
from agent.web.settings import WebSettings

TITLE_CHARS = 60
MAX_TURNS = 200
_BASH_RESULT = re.compile(r"\Aexit_code: (-?\d+)\nstdout:\n(.*)\nstderr:\n(.*)\Z", re.DOTALL)


class Rejected(Exception):
    """A request the user must be told about: over budget, rate limited, busy, not found, invalid."""

    def __init__(self, status: int, code: str, message: str, retry_after_s: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after_s = retry_after_s


def new_conversation_id() -> str:
    return f"w-{secrets.token_hex(8)}"


def make_title(message: str) -> str:
    line = " ".join(message.split())
    return line if len(line) <= TITLE_CHARS else line[: TITLE_CHARS - 1].rstrip() + "…"


_CONVERSATION_COLUMNS = """
    v.id, v.title, v.created_at, v.last_activity_at, v.sandbox_state,
    (SELECT count(*) FROM llm_calls c JOIN events e ON e.id = c.event_id
      WHERE e.conversation_id = v.id AND c.attempt = e.attempts AND NOT c.reserved) AS steps,
    (SELECT e.status FROM events e WHERE e.conversation_id = v.id ORDER BY e.id DESC LIMIT 1) AS last_status
"""


def list_conversations(conn: psycopg.Connection, email: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"SELECT {_CONVERSATION_COLUMNS} FROM conversations v WHERE v.owner_email = %s "
        "ORDER BY v.last_activity_at DESC LIMIT 200",
        (email,),
    ).fetchall()
    return [_conversation_view(r) for r in rows]


def get_conversation(conn: psycopg.Connection, conversation_id: str, email: str) -> dict[str, Any] | None:
    row = conn.execute(
        f"SELECT {_CONVERSATION_COLUMNS} FROM conversations v WHERE v.id = %s AND v.owner_email = %s",
        (conversation_id, email),
    ).fetchone()
    return _conversation_view(row) if row else None


def conversation_owner(conn: psycopg.Connection, conversation_id: str) -> str | None:
    return budget.conversation_owner(conn, conversation_id)


def _conversation_view(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": r["id"],
        "title": r["title"],
        "created_at": _iso(r["created_at"]),
        "last_activity_at": _iso(r["last_activity_at"]),
        "sandbox_state": r["sandbox_state"],
        "steps": int(r["steps"]),
        "busy": r["last_status"] in ("pending", "running"),
    }


def conversation_turns(conn: psycopg.Connection, conversation_id: str, email: str) -> list[dict[str, Any]] | None:
    """Every turn of a conversation the user owns, oldest first, or None if it isn't theirs."""
    if conversation_owner(conn, conversation_id) != email:
        return None
    events = conn.execute(
        "SELECT * FROM (SELECT * FROM events WHERE conversation_id = %s ORDER BY id DESC LIMIT %s) t ORDER BY id",
        (conversation_id, MAX_TURNS),
    ).fetchall()
    if not events:
        return []
    ids = [e["id"] for e in events]
    calls, actions = _latest_attempt_rows(conn, ids)
    return [_turn_view(e, calls.get(e["id"], []), actions.get(e["id"], [])) for e in events]


def turn(conn: psycopg.Connection, event_id: int, email: str) -> dict[str, Any] | None:
    event = conn.execute(
        "SELECT e.* FROM events e JOIN conversations v ON v.id = e.conversation_id "
        "WHERE e.id = %s AND v.owner_email = %s",
        (event_id, email),
    ).fetchone()
    if event is None:
        return None
    calls, actions = _latest_attempt_rows(conn, [event_id])
    return _turn_view(event, calls.get(event_id, []), actions.get(event_id, []))


def _latest_attempt_rows(conn: psycopg.Connection, event_ids: list[int]):
    calls: dict[int, list[dict[str, Any]]] = {}
    actions: dict[int, list[dict[str, Any]]] = {}
    for row in conn.execute(
        "SELECT c.* FROM llm_calls c JOIN events e ON e.id = c.event_id "
        "WHERE c.event_id = ANY(%s) AND c.attempt = e.attempts AND NOT c.reserved ORDER BY c.id",
        (event_ids,),
    ):
        calls.setdefault(row["event_id"], []).append(row)
    for row in conn.execute(
        "SELECT a.* FROM action_log a JOIN events e ON e.id = a.event_id "
        "WHERE a.event_id = ANY(%s) AND a.attempt = e.attempts ORDER BY a.id",
        (event_ids,),
    ):
        actions.setdefault(row["event_id"], []).append(row)
    return calls, actions


def _turn_view(event: dict[str, Any], calls: list[dict[str, Any]], actions: list[dict[str, Any]]) -> dict[str, Any]:
    steps: dict[int, dict[str, Any]] = {}

    def step(n: int) -> dict[str, Any]:
        return steps.setdefault(n, {"step": n, "text": "", "done": False, "model_ms": None, "tools": []})

    tokens_in = tokens_out = model_ms = 0
    for c in calls:
        s = step(c["step_no"])
        s.update(text=c["text"] or "", done=True, model_ms=c["latency_ms"])
        tokens_in += (c["input_tokens"] or 0) + (c["cache_creation_input_tokens"] or 0) + (c["cache_read_input_tokens"] or 0)
        tokens_out += c["output_tokens"] or 0
        model_ms += c["latency_ms"] or 0
    tools_ms = 0
    for a in actions:
        step(a["step_no"])["tools"].append(_tool_view(a))
        if a["status"] != "intent":
            tools_ms += a["exec_ms"] or 0

    claim_ms = _ms_between(event["created_at"], event["claimed_at"])
    total_ms = _ms_between(event["claimed_at"], event["finished_at"])
    return {
        "event_id": event["id"],
        "conversation_id": event["conversation_id"],
        "message": event["payload"],
        "status": event["status"],
        "attempt": event["attempts"],
        "stop_reason": event["stop_reason"],
        "error": _user_error(event),
        "created_at": _iso(event["created_at"]),
        "claimed_at": _iso(event["claimed_at"]),
        "finished_at": _iso(event["finished_at"]),
        "steps": [steps[n] for n in sorted(steps)],
        "stats": {
            "model_calls": len(calls),
            "enqueue_to_claim_ms": claim_ms,
            "wake_ms": event["sandbox_wake_ms"],
            "wake_kind": event["sandbox_wake_kind"],
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "model_ms": model_ms,
            "tools_ms": tools_ms,
            "total_ms": total_ms,
        },
    }


def _tool_view(a: dict[str, Any]) -> dict[str, Any]:
    output, stderr, exit_code = a["result"] or "", "", None
    if a["tool"] == "bash" and a["result"]:
        m = _BASH_RESULT.match(a["result"])
        if m:
            exit_code, output, stderr = int(m.group(1)), m.group(2), m.group(3)
    return {
        "id": a["id"],
        "name": a["tool"],
        "args": a["args"] or {},
        "status": "running" if a["status"] == "intent" else a["status"],
        "exit_code": exit_code,
        "output": output,
        "stderr": stderr,
        "duration_ms": a["exec_ms"],
    }


def _user_error(event: dict[str, Any]) -> str | None:
    if event["status"] == "failed":
        if event["stop_reason"] == "budget":
            return event["error"]
        if event["stop_reason"] == "error":
            return "The agent hit an error on this turn that retrying would not fix, so it stopped."
        return "The agent hit an internal error on this turn and gave up after retrying."
    if event["status"] == "pending" and event["attempts"] > 0:
        return "The last attempt failed; retrying."
    return None


def enqueue_message(
    conn: psycopg.Connection,
    settings: WebSettings,
    email: str,
    text: str,
    conversation_id: str | None = None,
) -> tuple[str, int]:
    """Queue a user message, creating the conversation if conversation_id is None.

    Checks, in order: message size, ownership, a turn already in progress,
    the per-user rate limit, and the daily budgets. Returns (conversation_id, event_id).
    """
    text = text.strip()
    if not text:
        raise Rejected(400, "empty", "Type a message first.")
    if len(text) > settings.max_message_chars:
        raise Rejected(400, "too_long", f"Messages are limited to {settings.max_message_chars:,} characters.")

    with conn.transaction():
        # One user's sends are serialized, so concurrent requests can't both slip under the rate limit.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"aoa-user:{email}",))
        if conversation_id is not None:
            if conversation_owner(conn, conversation_id) != email:
                raise Rejected(404, "not_found", "Conversation not found.")
            busy = conn.execute(
                "SELECT 1 FROM events WHERE conversation_id = %s AND status IN ('pending', 'running') LIMIT 1",
                (conversation_id,),
            ).fetchone()
            if busy:
                raise Rejected(409, "busy", "The agent is still working on your last message. Wait for it to finish.")
        _check_rate_limit(conn, settings, email)
        message = budget.status(conn, email).exceeded_message()
        if message:
            raise Rejected(402, "over_budget", message)
        if conversation_id is None:
            count = conn.execute(
                "SELECT count(*) AS n FROM conversations WHERE owner_email = %s", (email,),
            ).fetchone()["n"]
            if count >= settings.max_conversations_per_user:
                raise Rejected(
                    409, "conversation_limit",
                    f"You have reached the limit of {settings.max_conversations_per_user} conversations. "
                    "Send your message in an existing conversation.",
                )
            conversation_id = new_conversation_id()
            conn.execute(
                "INSERT INTO conversations (id, owner_email, title) VALUES (%s, %s, %s)",
                (conversation_id, email, make_title(text)),
            )
        event_id = db.enqueue(conn, conversation_id, text, source="web")
    return conversation_id, event_id


def _check_rate_limit(conn: psycopg.Connection, settings: WebSettings, email: str) -> None:
    row = conn.execute(
        """
        SELECT count(*) FILTER (WHERE e.created_at > now() - interval '1 minute') AS last_minute,
               count(*) AS last_hour,
               extract(epoch FROM min(e.created_at) FILTER (WHERE e.created_at > now() - interval '1 minute')
                                  + interval '1 minute' - now()) AS minute_wait,
               extract(epoch FROM min(e.created_at) + interval '1 hour' - now()) AS hour_wait
          FROM events e JOIN conversations v ON v.id = e.conversation_id
         WHERE v.owner_email = %s AND e.created_at > now() - interval '1 hour'
        """,
        (email,),
    ).fetchone()
    if row["last_minute"] >= settings.rate_per_minute:
        wait = max(1, int(float(row["minute_wait"] or 0)) + 1)
        raise Rejected(
            429, "rate_limited",
            f"You can send {settings.rate_per_minute} messages per minute. Try again in {wait} s.", wait,
        )
    if row["last_hour"] >= settings.rate_per_hour:
        wait = max(1, int(float(row["hour_wait"] or 0)) + 1)
        raise Rejected(
            429, "rate_limited",
            f"You can send {settings.rate_per_hour} messages per hour. Try again in {(wait + 59) // 60} min.", wait,
        )


def _ms_between(a: datetime | None, b: datetime | None) -> int | None:
    if a is None or b is None:
        return None
    return round((b - a).total_seconds() * 1000)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


ACTIVITY_DAYS = 7
ACTIVITY_LIMIT = 200


def schedules_view(conn: psycopg.Connection, email: str) -> list[dict[str, Any]]:
    from agent import schedules

    return [
        {
            "id": r["id"],
            "when": schedules.describe(r),
            "task": r["task"],
            "next_due_at": _iso(r["next_due_at"]),
            "runs": int(r["runs"]),
            "last_due_at": _iso(r["last_due_at"]),
            "conversation_id": r["conversation_id"],
            "conversation_title": r["conversation_title"],
        }
        for r in schedules.list_for(conn, email)
    ]


def delete_schedule(conn: psycopg.Connection, email: str, schedule_id: int) -> None:
    from agent import schedules

    if not schedules.delete(conn, email, schedule_id):
        raise Rejected(404, "not_found", "Schedule not found.")


def pending_approvals(conn: psycopg.Connection, email: str) -> list[dict[str, Any]]:
    """Schedule change requests waiting for the owner's answer in Telegram (the web view cannot approve)."""
    from agent import schedules

    return [
        {"id": r["id"], "action": r["action"], "when": schedules.describe(r), "task": r["task"],
         "schedule_id": r["schedule_id"], "conversation_id": r["conversation_id"],
         "conversation_title": r["conversation_title"], "tainted_domains": list(r["tainted_domains"]),
         "requested_in": r["requested_in"], "created_at": _iso(r["created_at"]), "expires_at": _iso(r["expires_at"])}
        for r in conn.execute(
            """SELECT q.*, v.title AS conversation_title, e.conversation_id AS requested_in
                 FROM schedule_requests q LEFT JOIN conversations v ON v.id = q.conversation_id
                 LEFT JOIN events e ON e.id = q.event_id
                WHERE q.owner_email = %s AND q.status = 'pending' AND q.expires_at > now()
                ORDER BY q.id DESC""",
            (email,),
        )
    ]


DELIVERY_RESOLUTIONS = ("delivered", "not_delivered")


def unresolved_deliveries(conn: psycopg.Connection, email: str) -> list[dict[str, Any]]:
    """Telegram messages whose delivery is unknown (at_most_once: never resent). The owner says what happened."""
    return [
        {"id": r["id"], "kind": r["kind"], "text": r["text"], "error": r["error"], "policy": r["policy"],
         "at": _iso(r["claimed_at"] or r["created_at"]), "conversation_id": r["conversation_id"]}
        for r in conn.execute(
            """SELECT o.*, e.conversation_id FROM telegram_outbox o LEFT JOIN events e ON e.id = o.event_id
                WHERE o.owner_email = %s AND o.status = 'unknown' AND o.resolution IS NULL
                ORDER BY o.id DESC LIMIT %s""",
            (email, ACTIVITY_LIMIT),
        )
    ]


def resolve_delivery(conn: psycopg.Connection, email: str, outbox_id: int, resolution: str) -> None:
    if resolution not in DELIVERY_RESOLUTIONS:
        raise Rejected(422, "bad_resolution", "Resolution must be delivered or not_delivered.")
    row = conn.execute(
        """UPDATE telegram_outbox SET resolution = %s, resolved_at = now()
            WHERE id = %s AND owner_email = %s AND status = 'unknown' AND resolution IS NULL RETURNING id""",
        (resolution, outbox_id, email),
    ).fetchone()
    if row is None:
        raise Rejected(404, "not_found", "No unresolved delivery with that id.")


def activity(conn: psycopg.Connection, email: str) -> list[dict[str, Any]]:
    """What the agent did on its own: scheduled runs, fetches, notifications, Telegram messages, and answered
    schedule change requests. Newest first."""
    from agent import schedules

    since = f"{ACTIVITY_DAYS} days"
    items: list[dict[str, Any]] = []
    for r in conn.execute(
        """SELECT r.id, r.due_at, r.status AS run_status, r.created_at, r.event_id, s.id AS schedule_id, s.task,
                  s.conversation_id, e.status AS event_status, e.finished_at, e.stop_reason, e.error,
                  (SELECT c.text FROM llm_calls c WHERE c.event_id = e.id AND c.attempt = e.attempts
                      AND NOT c.reserved ORDER BY c.id DESC LIMIT 1) AS answer,
                  (SELECT count(*) FROM action_log a WHERE a.event_id = e.id AND a.attempt = e.attempts) AS tool_calls
             FROM schedule_runs r JOIN schedules s ON s.id = r.schedule_id
             LEFT JOIN events e ON e.id = r.event_id
            WHERE s.owner_email = %s AND r.created_at > now() - %s::interval
            ORDER BY r.id DESC LIMIT %s""",
        (email, since, ACTIVITY_LIMIT),
    ):
        status = {"skipped_budget": "skipped: over budget", "skipped_busy": "skipped: previous run still going"}.get(
            r["run_status"]) or r["event_status"] or "queued"
        items.append({
            "kind": "scheduled_run", "at": _iso(r["created_at"]), "status": status,
            "title": f"Scheduled run of #{r['schedule_id']}",
            "detail": r["task"],
            "result": (r["answer"] if r["event_status"] == "done" else None)
                      or (r["error"] if r["event_status"] == "failed" else None),
            "meta": f"{r['tool_calls']} tool call(s)" if r["event_id"] else None,
            "conversation_id": r["conversation_id"], "event_id": r["event_id"],
        })
    for r in conn.execute(
        """SELECT a.id, a.tool, a.args, a.status, a.result, a.created_at, a.idem_key, a.exec_ms,
                  e.id AS event_id, e.conversation_id, e.source, o.id AS outbox_id, o.status AS outbox_status
             FROM action_log a JOIN events e ON e.id = a.event_id JOIN conversations v ON v.id = e.conversation_id
             LEFT JOIN telegram_outbox o ON o.idem_key = a.idem_key
            WHERE v.owner_email = %s AND a.tool IN ('fetch', 'notify') AND a.created_at > now() - %s::interval
              AND NOT (a.tool = 'notify' AND a.idem_key IS NULL AND a.status = 'done')
            ORDER BY a.id DESC LIMIT %s""",
        (email, since, ACTIVITY_LIMIT),
    ):
        args = r["args"] or {}
        result = r["result"] or ""
        if r["tool"] == "fetch":
            head = dict(line.split(": ", 1) for line in result.split("\n\n", 1)[0].splitlines() if ": " in line)
            title = f"Fetched {args.get('url', '')}"
            detail = (f"HTTP {head.get('status')} · {head.get('chars', '?')} chars · sha256 {head.get('sha256_16')}"
                      if r["status"] == "done" and "status" in head else result)
        else:
            title = "Notified you on Telegram"
            detail = args.get("message", "")
            if r["status"] == "failed":
                detail += f"\n\nNot sent: {result}"
        status = "running" if r["status"] == "intent" else r["status"]
        if r["tool"] == "notify" and r["outbox_id"] is not None:
            title = f"Notified you on Telegram (#{r['outbox_id']})"
            status = {"sent": "done", "pending": "retrying", "sending": "running"}.get(r["outbox_status"],
                                                                                       r["outbox_status"])
        items.append({
            "kind": r["tool"], "at": _iso(r["created_at"]),
            "status": status,
            "title": title, "detail": detail, "result": None,
            "meta": f"from a {r['source']} turn" if r["source"] else None,
            "conversation_id": r["conversation_id"], "event_id": r["event_id"],
        })
    for r in conn.execute(
        """SELECT o.*, e.conversation_id FROM telegram_outbox o LEFT JOIN events e ON e.id = o.event_id
            WHERE o.owner_email = %s AND o.kind IN ('answer', 'error', 'budget')
              AND o.created_at > now() - %s::interval
            ORDER BY o.id DESC LIMIT %s""",
        (email, since, ACTIVITY_LIMIT),
    ):
        title = {"answer": "Replied on Telegram", "error": "Told you on Telegram that a turn failed",
                 "budget": "Told you on Telegram that scheduled runs are skipped"}[r["kind"]]
        items.append({
            "kind": "telegram", "at": _iso(r["created_at"]), "status": r["status"],
            "title": title, "detail": r["text"], "result": None, "meta": None,
            "conversation_id": r["conversation_id"], "event_id": r["event_id"],
        })
    for r in conn.execute(
        """SELECT q.*, e.conversation_id AS requested_in FROM schedule_requests q LEFT JOIN events e ON e.id = q.event_id
            WHERE q.owner_email = %s AND q.status <> 'pending' AND q.decided_at > now() - %s::interval
            ORDER BY q.id DESC LIMIT %s""",
        (email, since, ACTIVITY_LIMIT),
    ):
        what = (f"create a schedule ({schedules.describe(r)})" if r["action"] == "create"
                else f"delete schedule #{r['schedule_id']}")
        items.append({
            "kind": "approval", "at": _iso(r["decided_at"]), "status": r["status"],
            "title": f"Request #{r['id']} to {what}",
            "detail": f"Task: {r['task']}\n\n{r['result'] or ''}".strip(), "result": None,
            "meta": ("read untrusted content: " + ", ".join(r["tainted_domains"])) if r["tainted_domains"] else None,
            "conversation_id": r["requested_in"], "event_id": r["event_id"],
        })
    items.sort(key=lambda item: item["at"], reverse=True)
    return items[:ACTIVITY_LIMIT]
