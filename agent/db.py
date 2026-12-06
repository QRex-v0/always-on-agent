"""PostgreSQL access: schema, event queue, conversation history, and the action log."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from agent import config

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
NOTIFY_CHANNEL = "new_event"
# Every change to a turn (claimed, model call, tool start/end, done, ...) is announced here, for the web UI.
PROGRESS_CHANNEL = "turn_progress"
# pg_notify payloads are limited to 8000 bytes; text deltas are split to stay well under it.
MAX_NOTIFY_TEXT_CHARS = 1500
MAX_ATTEMPTS = 3
DEFAULT_LEASE_S = 600.0
MAX_ERROR_CHARS = 4000
# Arbitrary constant: serializes concurrent apply_schema calls from workers starting together.
_SCHEMA_LOCK_KEY = 0x616F61  # "aoa"


class LeaseLostError(RuntimeError):
    """The event was re-claimed by another worker (or finished) while this one held it."""


def connect(url: str | None = None, autocommit: bool = True) -> psycopg.Connection[dict[str, Any]]:
    return psycopg.connect(url or config.DATABASE_URL, autocommit=autocommit, row_factory=dict_row)


def apply_schema(conn: psycopg.Connection) -> None:
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    with conn.transaction():
        # Concurrent CREATE ... IF NOT EXISTS can still collide on the catalog.
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
        conn.execute(sql)


def enqueue(
    conn: psycopg.Connection,
    conversation_id: str,
    payload: str,
    *,
    source: str | None = None,
    reply_chat_id: int | None = None,
    schedule_id: int | None = None,
) -> int:
    with conn.transaction():
        # Coordinate with idle cleanup, including sends made through the CLI.
        conn.execute(
            "UPDATE conversations SET last_activity_at = clock_timestamp(), sandbox_cleaned_at = NULL WHERE id = %s",
            (conversation_id,),
        )
        row = conn.execute(
            """INSERT INTO events (conversation_id, payload, status, source, reply_chat_id, schedule_id)
               VALUES (%s, %s, 'pending', %s, %s, %s) RETURNING id""",
            (conversation_id, payload, source, reply_chat_id, schedule_id),
        ).fetchone()
        # NOTIFY is delivered only when this transaction commits.
        conn.execute(f"NOTIFY {NOTIFY_CHANNEL}")
        notify_progress(conn, conversation_id, row["id"], "enqueued")
    return row["id"]


def notify_progress(
    conn: psycopg.Connection, conversation_id: str, event_id: int | None, kind: str, **extra: Any
) -> None:
    """Announce a change to a conversation on PROGRESS_CHANNEL.

    Inside a transaction, the notification is delivered on commit; on an autocommit
    connection, at once. Listeners re-read the database, so a lost notification only
    delays an update; text deltas are the exception and are best-effort.
    """
    payload = json.dumps({"c": conversation_id, "e": event_id, "k": kind, **extra}, ensure_ascii=False)
    conn.execute("SELECT pg_notify(%s, %s)", (PROGRESS_CHANNEL, payload))


def claim_event(conn: psycopg.Connection, lease_s: float = DEFAULT_LEASE_S) -> dict[str, Any] | None:
    """Atomically lease the oldest claimable event, or return None.

    An event is skipped while an earlier event on its conversation is still pending or
    running, so one conversation's turns never overlap and always run in order.
    """
    with conn.transaction():
        return conn.execute(
            """
            UPDATE events
               SET status = 'running',
                   claimed_at = now(),
                   lease_until = now() + make_interval(secs => %s),
                   attempts = attempts + 1
             WHERE id = (
                   SELECT e.id FROM events e
                    WHERE (e.status = 'pending' OR (e.status = 'running' AND e.lease_until < now()))
                      AND e.attempts < %s
                      AND NOT EXISTS (
                          SELECT 1 FROM events p
                           WHERE p.conversation_id = e.conversation_id
                             AND p.id < e.id
                             AND p.status IN ('pending', 'running'))
                    ORDER BY e.id
                    LIMIT 1
                      FOR UPDATE SKIP LOCKED)
            RETURNING *
            """,
            (float(lease_s), MAX_ATTEMPTS),
        ).fetchone()


def fail_exhausted(conn: psycopg.Connection) -> list[int]:
    """Mark running events whose lease expired after the last allowed attempt as failed."""
    with conn.transaction():
        rows = conn.execute(
            """
            UPDATE events
               SET status = 'failed', finished_at = now(), lease_until = NULL,
                   error = coalesce(error, 'lease expired after final attempt')
             WHERE status = 'running' AND lease_until < now() AND attempts >= %s
            RETURNING id
            """,
            (MAX_ATTEMPTS,),
        ).fetchall()
    return [row["id"] for row in rows]


def renew_lease(conn: psycopg.Connection, event: dict[str, Any], lease_s: float = DEFAULT_LEASE_S) -> None:
    with conn.transaction():
        cur = conn.execute(
            """
            UPDATE events SET lease_until = now() + make_interval(secs => %s)
             WHERE id = %s AND status = 'running' AND attempts = %s
            """,
            (float(lease_s), event["id"], event["attempts"]),
        )
        if cur.rowcount != 1:
            raise LeaseLostError(f"event {event['id']} attempt {event['attempts']} no longer holds its lease")


def record_wake(conn: psycopg.Connection, event: dict[str, Any], wake_ms: int, kind: str) -> None:
    with conn.transaction():
        cur = conn.execute(
            """
            UPDATE events SET sandbox_wake_ms = %s, sandbox_wake_kind = %s
             WHERE id = %s AND status = 'running' AND attempts = %s
            """,
            (wake_ms, kind, event["id"], event["attempts"]),
        )
        if cur.rowcount != 1:
            raise LeaseLostError(f"event {event['id']} attempt {event['attempts']} no longer holds its lease")


def load_history(conn: psycopg.Connection, conversation_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT role, content FROM messages WHERE conversation_id = %s ORDER BY seq", (conversation_id,)
    ).fetchall()
    return [{"role": row["role"], "content": row["content"]} for row in rows]


def complete_event(
    conn: psycopg.Connection,
    event: dict[str, Any],
    new_messages: list[dict[str, Any]],
    stop_reason: str | None = None,
    also: Callable[[psycopg.Connection], None] | None = None,
) -> None:
    """Write the turn's messages and mark the event done, all in one transaction.

    The status check fences out a worker whose lease was taken over: its messages
    are rolled back along with everything else. `also` runs inside the same
    transaction (for example, to queue the answer for Telegram).
    """
    with conn.transaction():
        cur = conn.execute(
            """
            UPDATE events SET status = 'done', finished_at = now(), lease_until = NULL, error = NULL,
                              stop_reason = %s
             WHERE id = %s AND status = 'running' AND attempts = %s
            """,
            (stop_reason, event["id"], event["attempts"]),
        )
        if cur.rowcount != 1:
            raise LeaseLostError(f"event {event['id']} attempt {event['attempts']} no longer holds its lease")
        next_seq = conn.execute(
            "SELECT coalesce(max(seq) + 1, 0) AS next FROM messages WHERE conversation_id = %s",
            (event["conversation_id"],),
        ).fetchone()["next"]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO messages (conversation_id, seq, role, content, event_id) VALUES (%s, %s, %s, %s, %s)",
                [
                    (event["conversation_id"], next_seq + i, msg["role"], Jsonb(msg["content"]), event["id"])
                    for i, msg in enumerate(new_messages)
                ],
            )
        conn.execute(
            "UPDATE conversations SET last_activity_at = now() WHERE id = %s", (event["conversation_id"],)
        )
        if also is not None:
            also(conn)


def fail_event(conn: psycopg.Connection, event: dict[str, Any], error: str, stop_reason: str) -> bool:
    """Mark the event failed at once, without retries (for example, over budget).

    Returns False if this worker no longer held the event.
    """
    with conn.transaction():
        cur = conn.execute(
            """
            UPDATE events SET status = 'failed', finished_at = now(), lease_until = NULL,
                              error = %s, stop_reason = %s
             WHERE id = %s AND status = 'running' AND attempts = %s
            """,
            (error[:MAX_ERROR_CHARS], stop_reason, event["id"], event["attempts"]),
        )
        conn.execute(
            "UPDATE conversations SET last_activity_at = now() WHERE id = %s", (event["conversation_id"],)
        )
    return cur.rowcount == 1


def set_sandbox_state(conn: psycopg.Connection, conversation_id: str, state: str) -> None:
    """Record whether a web conversation's sandbox is awake or asleep (no-op for CLI conversations)."""
    with conn.transaction():
        conn.execute("UPDATE conversations SET sandbox_state = %s WHERE id = %s", (state, conversation_id))


def release_failed(conn: psycopg.Connection, event: dict[str, Any], error: str) -> str | None:
    """Return a failed attempt to 'pending', or 'failed' once attempts are used up.

    Returns the new status, or None if this worker no longer held the event.
    """
    with conn.transaction():
        row = conn.execute(
            """
            UPDATE events
               SET status = CASE WHEN attempts >= %(max)s THEN 'failed' ELSE 'pending' END,
                   finished_at = CASE WHEN attempts >= %(max)s THEN now() END,
                   lease_until = NULL,
                   error = %(error)s
             WHERE id = %(id)s AND status = 'running' AND attempts = %(attempts)s
            RETURNING status
            """,
            {"max": MAX_ATTEMPTS, "error": error[:MAX_ERROR_CHARS], "id": event["id"], "attempts": event["attempts"]},
        ).fetchone()
    return row["status"] if row else None


def log_intent(
    conn: psycopg.Connection,
    *,
    event_id: int,
    step_no: int,
    kind: str,
    tool: str,
    args: dict[str, Any],
    model_output: dict[str, Any],
    idem_key: str,
    attempt: int | None = None,
) -> int:
    with conn.transaction():
        row = conn.execute(
            """
            INSERT INTO action_log (event_id, step_no, kind, tool, args, model_output, status, idem_key, attempt)
            VALUES (%s, %s, %s, %s, %s, %s, 'intent', %s, %s)
            RETURNING id
            """,
            (event_id, step_no, kind, tool, Jsonb(args), Jsonb(model_output), idem_key, attempt),
        ).fetchone()
    return row["id"]


def log_external_intent(
    conn: psycopg.Connection,
    *,
    event_id: int,
    step_no: int,
    tool: str,
    args: dict[str, Any],
    model_output: dict[str, Any],
    idem_key: str,
    attempt: int | None = None,
) -> tuple[int, dict[str, Any] | None]:
    """Log an external action that must happen at most once per idem_key.

    Returns (action_id, prior). prior is None when this call should act. Otherwise it is
    the earlier row with the same key (done, or left as intent by an attempt that stopped):
    this call gets its own row, without the key, and must not act again. A key whose earlier
    row failed is handed to the new row, so a failed send can be tried again.
    """
    insert = """INSERT INTO action_log (event_id, step_no, kind, tool, args, model_output, status, idem_key, attempt)
                VALUES (%s, %s, 'external', %s, %s, %s, 'intent', %s, %s)"""

    def values(key: str | None) -> tuple[Any, ...]:
        return (event_id, step_no, tool, Jsonb(args), Jsonb(model_output), key, attempt)

    with conn.transaction():
        row = conn.execute(insert + " ON CONFLICT (idem_key) DO NOTHING RETURNING id", values(idem_key)).fetchone()
        if row is not None:
            return row["id"], None
        prior = conn.execute("SELECT * FROM action_log WHERE idem_key = %s FOR UPDATE", (idem_key,)).fetchone()
        if prior["status"] == "failed":
            conn.execute("UPDATE action_log SET idem_key = NULL WHERE id = %s", (prior["id"],))
            return conn.execute(insert + " RETURNING id", values(idem_key)).fetchone()["id"], None
        return conn.execute(insert + " RETURNING id", values(None)).fetchone()["id"], prior


def log_llm_call(
    conn: psycopg.Connection,
    *,
    event_id: int,
    step_no: int,
    model: str,
    stop_reason: str | None,
    input_tokens: int,
    output_tokens: int,
    cache_creation_input_tokens: int,
    cache_read_input_tokens: int,
    latency_ms: int,
    attempt: int | None = None,
    text: str | None = None,
    cost_usd: float | None = None,
) -> None:
    # Committed on its own, outside the turn's message transaction, so failed attempts still show their cost.
    with conn.transaction():
        conn.execute(
            """
            INSERT INTO llm_calls (event_id, step_no, model, stop_reason, input_tokens, output_tokens,
                                   cache_creation_input_tokens, cache_read_input_tokens, latency_ms,
                                   attempt, text, cost_usd)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                event_id, step_no, model, stop_reason, input_tokens, output_tokens,
                cache_creation_input_tokens, cache_read_input_tokens, latency_ms,
                attempt, text, cost_usd,
            ),
        )


def log_result(
    conn: psycopg.Connection, action_id: int, *, status: str, result: str, exec_ms: int, wall_ms: int
) -> None:
    with conn.transaction():
        conn.execute(
            "UPDATE action_log SET status = %s, result = %s, exec_ms = %s, wall_ms = %s WHERE id = %s",
            (status, result, exec_ms, wall_ms, action_id),
        )


def conversation_messages(conn: psycopg.Connection, conversation_id: str) -> list[dict[str, Any]]:
    return conn.execute(
        "SELECT seq, role, content, event_id, created_at FROM messages WHERE conversation_id = %s ORDER BY seq",
        (conversation_id,),
    ).fetchall()


def conversation_events(conn: psycopg.Connection, conversation_id: str) -> list[dict[str, Any]]:
    return conn.execute("SELECT * FROM events WHERE conversation_id = %s ORDER BY id", (conversation_id,)).fetchall()


def conversation_actions(conn: psycopg.Connection, conversation_id: str) -> list[dict[str, Any]]:
    return conn.execute(
        """
        SELECT a.* FROM action_log a JOIN events e ON e.id = a.event_id
         WHERE e.conversation_id = %s ORDER BY a.id
        """,
        (conversation_id,),
    ).fetchall()


def conversation_llm_calls(conn: psycopg.Connection, conversation_id: str) -> list[dict[str, Any]]:
    return conn.execute(
        """
        SELECT c.* FROM llm_calls c JOIN events e ON e.id = c.event_id
         WHERE e.conversation_id = %s ORDER BY c.id
        """,
        (conversation_id,),
    ).fetchall()


TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def sum_tokens(calls: list[dict[str, Any]]) -> dict[str, int]:
    return {field: sum(call[field] or 0 for call in calls) for field in TOKEN_FIELDS}


def conversation_token_totals(conn: psycopg.Connection, conversation_id: str) -> dict[str, int]:
    row = conn.execute(
        """
        SELECT coalesce(sum(c.input_tokens), 0)                AS input_tokens,
               coalesce(sum(c.output_tokens), 0)               AS output_tokens,
               coalesce(sum(c.cache_creation_input_tokens), 0) AS cache_creation_input_tokens,
               coalesce(sum(c.cache_read_input_tokens), 0)     AS cache_read_input_tokens
          FROM llm_calls c JOIN events e ON e.id = c.event_id
         WHERE e.conversation_id = %s
        """,
        (conversation_id,),
    ).fetchone()
    return {field: int(row[field]) for field in TOKEN_FIELDS}
