"""Approval for schedule changes the model asks for.

schedule_create and schedule_delete only file a request. The owner gets a Telegram message that
describes the change, with Approve / Reject buttons; nothing changes until Approve is pressed in
the chat the request was sent to. A request not answered within APPROVAL_TTL_H is rejected
(schedules.expire_requests), and an expired request is never applied, even if a button press
arrives late.

A turn that read fetch results (the turn's own, or earlier ones still in its history) is tainted:
the message names the domains, because the change may have been suggested by that content.
"""

import hmac
import secrets
from typing import Any

import psycopg

from agent import budget, db, schedules, telegram

APPROVAL_TTL_H = 24
MAX_PENDING_PER_USER = 5
TASK_QUOTE = "| "
_CALLBACK_PREFIX = "sr"


class ApprovalError(ValueError):
    """The request was not filed; the message is shown to the model."""


def request_create(
    conn: psycopg.Connection,
    owner: str,
    event: dict[str, Any],
    task: str,
    *,
    cron: str | None,
    interval_minutes: int | None,
    conversation_id: str | None,
    tainted_domains: list[str],
) -> dict[str, Any]:
    """File a create request. conversation_id None means a new conversation, made on approval."""
    try:
        task, cron, interval_s, _ = schedules.check(conn, task, cron=cron, interval_minutes=interval_minutes)
        if conversation_id is not None and budget.conversation_owner(conn, conversation_id) != owner:
            raise schedules.ScheduleError(f"conversation {conversation_id} not found")
        schedules.check_room(conn, owner)
    except schedules.ScheduleError as exc:
        raise ApprovalError(str(exc)) from None
    return _file(conn, owner, event, tainted_domains, action="create", task=task, cron=cron,
                 interval_s=interval_s, conversation_id=conversation_id, schedule_id=None)


def request_delete(
    conn: psycopg.Connection, owner: str, event: dict[str, Any], schedule_id: int, tainted_domains: list[str]
) -> dict[str, Any]:
    target = conn.execute(
        "SELECT * FROM schedules WHERE id = %s AND owner_email = %s AND deleted_at IS NULL", (schedule_id, owner)
    ).fetchone()
    if target is None:
        raise ApprovalError(f"schedule #{schedule_id} not found")
    return _file(conn, owner, event, tainted_domains, action="delete", task=target["task"], cron=target["cron"],
                 interval_s=target["interval_s"], conversation_id=target["conversation_id"], schedule_id=schedule_id)


def _file(conn: psycopg.Connection, owner: str, event: dict[str, Any], tainted: list[str], **fields: Any) -> dict[str, Any]:
    schedules.expire_requests(conn)
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"aoa-schedreq:{owner}",))
        chat_id = telegram.owner_chat(conn, owner)
        if chat_id is None:
            raise ApprovalError("schedule changes need the user's approval in Telegram, and no Telegram chat is "
                                "linked to this user (run `agent telegram link`); nothing was changed")
        pending = conn.execute(
            "SELECT count(*) AS n FROM schedule_requests WHERE owner_email = %s AND status = 'pending'", (owner,)
        ).fetchone()["n"]
        if pending >= MAX_PENDING_PER_USER:
            raise ApprovalError(f"{pending} schedule changes are already waiting for the user's approval; "
                                "wait for answers before asking for more")
        row = conn.execute(
            """INSERT INTO schedule_requests (owner_email, action, task, cron, interval_s, conversation_id,
                                              schedule_id, event_id, tainted_domains, chat_id, token, expires_at)
               VALUES (%(owner)s, %(action)s, %(task)s, %(cron)s, %(interval_s)s, %(conversation_id)s,
                       %(schedule_id)s, %(event_id)s, %(tainted)s, %(chat_id)s, %(token)s,
                       now() + make_interval(hours => %(ttl)s))
               RETURNING *""",
            {**fields, "owner": owner, "event_id": event["id"], "tainted": sorted(set(tainted)),
             "chat_id": chat_id, "token": secrets.token_urlsafe(9), "ttl": APPROVAL_TTL_H},
        ).fetchone()
        outbox_id = telegram.queue_message(
            conn, chat_id, approval_text(conn, row, event), kind="approval", owner_email=owner,
            event_id=event["id"], idem_key=f"schedreq:{row['id']}", reply_markup=_buttons(row),
        )
    return {**row, "outbox_id": outbox_id}


def _buttons(row: dict[str, Any]) -> dict[str, Any]:
    data = f"{_CALLBACK_PREFIX}:{{}}:{row['id']}:{row['token']}"
    return {"inline_keyboard": [[
        {"text": "Approve", "callback_data": data.format("a")},
        {"text": "Reject", "callback_data": data.format("r")},
    ]]}


def _conversation_label(conn: psycopg.Connection, conversation_id: str) -> str:
    row = conn.execute("SELECT title FROM conversations WHERE id = %s", (conversation_id,)).fetchone()
    return f'"{row["title"]}" ({conversation_id})' if row else conversation_id


def approval_text(conn: psycopg.Connection, row: dict[str, Any], event: dict[str, Any]) -> str:
    """The Telegram message the owner decides on.

    Everything the server knows comes first; the task, which the model wrote, comes last and quoted.
    A task is free text up to schedules.MAX_TASK_CHARS, newlines included, so unquoted it could print
    a second, innocuous-looking request above the real one. Quoted it cannot be mistaken for a field,
    and if Telegram's length limit cuts the message, it cuts the task, not the facts.
    """
    when = schedules.describe(row)
    if row["action"] == "create":
        lines = [f"Approve a new schedule? (request #{row['id']})", f"When: {when}"]
    else:
        lines = [f"Approve deleting schedule #{row['schedule_id']}? (request #{row['id']})", f"When: {when}"]
    if row["conversation_id"] is None:
        lines.append("Conversation: a new conversation for this schedule")
    else:
        lines.append(f"Conversation: {_conversation_label(conn, row['conversation_id'])}")
    origin = {"telegram": "a Telegram message", "schedule": f"a scheduled run of schedule #{event.get('schedule_id')}",
              "web": "a web message"}.get(event.get("source") or "", "a message")
    lines.append(f"Asked for by the agent while answering {origin} in {_conversation_label(conn, event['conversation_id'])}")
    if row["tainted_domains"]:
        lines.append("")
        lines.append("Warning: requested in a turn that read untrusted content: " + ", ".join(row["tainted_domains"]))
    lines.append("")
    lines.append(f"Nothing changes unless you approve. No answer in {APPROVAL_TTL_H} h means rejected.")
    lines.append("")
    lines.append(f"Task, as the agent wrote it (each line quoted with {TASK_QUOTE.strip()}):")
    lines.extend(quoted_task(row["task"]))
    return "\n".join(lines)


def quoted_task(task: str) -> list[str]:
    """The task as quoted lines. splitlines() also breaks on \r and the Unicode line separators,
    so no rendered line of the task can start outside the quote."""
    return [f"{TASK_QUOTE}{line}".rstrip() for line in str(task or "").splitlines()] or [f"{TASK_QUOTE}(empty)"]


def handle_callback(conn: psycopg.Connection, query: dict[str, Any]) -> tuple[str, str | None]:
    """Handle a button press inside the caller's transaction.

    Returns (outcome, text for answerCallbackQuery). The text is None when the press is ignored
    without any answer (chats that are not linked).
    """
    message = query.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    if chat.get("type") != "private" or not isinstance(chat_id, int) or (query.get("from") or {}).get("id") != chat_id:
        return "ignored: not a private chat", None
    linked = conn.execute("SELECT owner_email FROM telegram_chats WHERE chat_id = %s", (chat_id,)).fetchone()
    if linked is None:
        return "ignored: unlinked chat", None
    parts = str(query.get("data") or "").split(":")
    if len(parts) != 4 or parts[0] != _CALLBACK_PREFIX or parts[1] not in ("a", "r") or not parts[2].isdigit():
        return "ignored: unknown button", "Unknown button."
    approve, request_id, token = parts[1] == "a", int(parts[2]), parts[3]
    row = conn.execute("SELECT * FROM schedule_requests WHERE id = %s FOR UPDATE", (request_id,)).fetchone()
    if (row is None or not hmac.compare_digest(row["token"], token) or row["chat_id"] != chat_id
            or row["owner_email"] != linked["owner_email"]):
        return "ignored: no such request for this chat", "No such request."
    if row["status"] != "pending":
        return f"ignored: already {row['status']}", f"Already {row['status']}."
    if conn.execute("SELECT %s <= now() AS late", (row["expires_at"],)).fetchone()["late"]:
        _decide(conn, row, "expired", "no answer in time")
        telegram.queue_message(conn, chat_id, f"Schedule change request #{row['id']} got no answer in time, so it was "
                               "rejected.", kind="info", owner_email=row["owner_email"],
                               idem_key=f"schedreq-expired:{row['id']}")
        return "expired", "This request expired, so it was rejected. Nothing changed."
    if not approve:
        _decide(conn, row, "rejected", "rejected by the user")
        _tell(conn, row, f"Rejected request #{row['id']}. Nothing changed.")
        return "rejected", "Rejected. Nothing changed."
    try:
        with conn.transaction():
            result, schedule_id = _apply(conn, row)
    except schedules.ScheduleError as exc:
        _decide(conn, row, "failed", str(exc))
        _tell(conn, row, f"Request #{row['id']} was approved but could not be applied: {exc}")
        return "failed: " + str(exc), "Could not apply it."
    _decide(conn, row, "approved", result, schedule_id)
    _tell(conn, row, f"Approved request #{row['id']}: {result}.")
    return "approved", "Approved."


def _apply(conn: psycopg.Connection, row: dict[str, Any]) -> tuple[str, int | None]:
    owner = row["owner_email"]
    if row["action"] == "delete":
        if schedules.delete(conn, owner, row["schedule_id"]):
            return f"deleted schedule #{row['schedule_id']}", row["schedule_id"]
        return f"schedule #{row['schedule_id']} was already gone", row["schedule_id"]
    conversation_id = row["conversation_id"] or new_conversation(conn, owner, row["task"])
    created = schedules.create(
        conn, owner, conversation_id, row["task"], cron=row["cron"],
        interval_minutes=row["interval_s"] // 60 if row["interval_s"] else None,
        created_by_event=row["event_id"],
    )
    return (f"created schedule #{created['id']} ({schedules.describe(created)}), first run "
            f"{created['next_due_at']:%Y-%m-%d %H:%M %Z}"), created["id"]


def _decide(conn: psycopg.Connection, row: dict[str, Any], status: str, result: str,
            schedule_id: int | None = None) -> None:
    conn.execute(
        """UPDATE schedule_requests SET status = %s, result = %s, decided_at = now(),
                  schedule_id = COALESCE(%s, schedule_id) WHERE id = %s""",
        (status, result[:500], schedule_id, row["id"]),
    )
    asked = conn.execute("SELECT conversation_id FROM events WHERE id = %s", (row["event_id"],)).fetchone()
    if asked:
        db.notify_progress(conn, asked["conversation_id"], None, "schedule")  # refreshes an open Activity view


def _tell(conn: psycopg.Connection, row: dict[str, Any], text: str) -> None:
    telegram.queue_message(conn, row["chat_id"], text, kind="info", owner_email=row["owner_email"],
                           idem_key=f"schedreq-decided:{row['id']}")


def new_conversation(conn: psycopg.Connection, owner: str, task: str) -> str:
    from agent.web import store

    conversation_id = store.new_conversation_id()
    conn.execute(
        "INSERT INTO conversations (id, owner_email, title) VALUES (%s, %s, %s)",
        (conversation_id, owner, store.make_title(f"Scheduled: {task}")),
    )
    return conversation_id
