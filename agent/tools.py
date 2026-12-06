"""Host tools: run by the worker on the host, outside the sandbox.

notify, schedule_create and schedule_delete are 'external': each call is keyed
`{tool}:{event_id}:{n}` (the n-th call of that tool in the turn). A retry of the turn that
reaches the same call finds the earlier action_log row and returns its result instead of
acting again, so a notification is never sent twice for one turn.
fetch and schedule_list only read, so a retry may run them again ('env').
"""

import logging
from dataclasses import dataclass, field
from typing import Any

import psycopg

from agent import budget, config, schedules, telegram
from agent.fetch import fetch as fetch_url
from agent.loop import HostTool

log = logging.getLogger(__name__)

MAX_NOTIFY_CHARS = 3500


class ToolError(RuntimeError):
    pass


@dataclass
class ToolContext:
    conn: psycopg.Connection
    event: dict[str, Any]
    telegram_api: telegram.TelegramAPI | None = None
    owner: str | None = None
    # Filled in by the worker's observer before each call runs.
    action_ids: dict[str, int] = field(default_factory=dict)
    replays: dict[str, dict[str, Any]] = field(default_factory=dict)
    external_calls: dict[str, int] = field(default_factory=dict)


def build(ctx: ToolContext) -> list[HostTool]:
    ctx.owner = budget.conversation_owner(ctx.conn, ctx.event["conversation_id"])
    return [
        HostTool(
            name="fetch",
            description=(
                "GET a web page and return it as text (HTML is stripped to readable text). Runs on the server, "
                "not in the sandbox. Only allowlisted domains; 10 s timeout; 2 MB cap. The output starts with "
                "url, status, content_type and sha256_16 (a hash of the text, handy for change checks)."
            ),
            input_schema={
                "type": "object",
                "properties": {"url": {"type": "string", "description": "http(s) URL to GET."}},
                "required": ["url"],
            },
            kind="env",
            run=lambda args, call_id: fetch_url(str(args.get("url", ""))).render(),
        ),
        HostTool(
            name="notify",
            description=(
                "Send the user a Telegram message. Use it only when the user asked to be told about "
                f"something. At most {config.NOTIFY_PER_HOUR} per hour."
            ),
            input_schema={
                "type": "object",
                "properties": {"message": {"type": "string", "description": "Plain text, at most 3500 characters."}},
                "required": ["message"],
            },
            kind="external",
            run=_once(ctx, lambda args, call_id: _notify(ctx, args, call_id)),
        ),
        HostTool(
            name="schedule_create",
            description=(
                "Run a task on a schedule. Give exactly one of interval_minutes or cron (5 fields, "
                f"{config.SCHEDULE_TIMEZONE}). Minimum interval {config.SCHEDULE_MIN_INTERVAL_MIN} min; at most "
                f"{config.MAX_SCHEDULES_PER_USER} schedules per user. Each run is a new turn with the task as its "
                "message; its final answer is not sent to the user, so the task should say when to use notify. "
                "conversation: 'new' (default) runs it in its own conversation; 'current' runs it here."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "task": {"type": "string", "description": "What to do on each run, self-contained."},
                    "interval_minutes": {"type": "integer", "description": "Run every N minutes."},
                    "cron": {"type": "string", "description": "Cron expression, e.g. '0 9 * * 1-5'."},
                    "conversation": {"type": "string", "description": "'new' (default) or 'current'."},
                },
                "required": ["task"],
            },
            kind="external",
            run=_once(ctx, lambda args, call_id: _schedule_create(ctx, args)),
        ),
        HostTool(
            name="schedule_list",
            description="List the user's schedules: id, when, task, next run.",
            input_schema={"type": "object", "properties": {}},
            kind="env",
            run=lambda args, call_id: _schedule_list(ctx),
        ),
        HostTool(
            name="schedule_delete",
            description="Delete one of the user's schedules by id.",
            input_schema={
                "type": "object",
                "properties": {"schedule_id": {"type": "integer"}},
                "required": ["schedule_id"],
            },
            kind="external",
            run=_once(ctx, lambda args, call_id: _schedule_delete(ctx, args)),
        ),
    ]


def _once(ctx: ToolContext, fn):
    def run(args: dict[str, Any], call_id: str) -> str:
        prior = ctx.replays.get(call_id)
        if prior is None:
            return fn(args, call_id)
        if prior["status"] == "done":
            return f"Already done by an earlier attempt of this turn; not repeated. Earlier result: {prior['result']}"
        return ("An earlier attempt of this turn stopped while doing this, so it may or may not have happened. "
                "Not repeated.")
    return run


def _require_owner(ctx: ToolContext) -> str:
    if ctx.owner is None:
        raise ToolError("this conversation has no owner (CLI conversation); this tool needs a user")
    return ctx.owner


def _notify(ctx: ToolContext, args: dict[str, Any], call_id: str) -> str:
    message = str(args.get("message", "")).strip()
    if not message:
        raise ToolError("message is empty")
    if len(message) > MAX_NOTIFY_CHARS:
        raise ToolError(f"message is longer than {MAX_NOTIFY_CHARS} characters")
    owner = _require_owner(ctx)
    if ctx.telegram_api is None:
        raise ToolError("Telegram is not configured on the server (TELEGRAM_BOT_TOKEN); not sent")
    conn = ctx.conn
    chat_id = telegram.owner_chat(conn, owner)
    if chat_id is None:
        raise ToolError("no Telegram chat is linked to this user (run `agent telegram link`); not sent")
    action_id = ctx.action_ids[call_id]
    # The lock serializes one user's sends, so concurrent turns cannot both slip under the limit.
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"aoa-notify:{owner}",))
        sent = conn.execute(
            """SELECT count(*) AS n FROM action_log a JOIN events e ON e.id = a.event_id
                 JOIN conversations v ON v.id = e.conversation_id
                WHERE v.owner_email = %s AND a.tool = 'notify' AND a.idem_key IS NOT NULL AND a.id <> %s
                  AND a.created_at > now() - interval '1 hour'
                  AND (a.status = 'done' OR (a.status = 'intent' AND a.created_at < now() - interval '5 minutes'))""",
            (owner, action_id),
        ).fetchone()["n"]
        if sent >= config.NOTIFY_PER_HOUR:
            raise ToolError(f"rate limited: at most {config.NOTIFY_PER_HOUR} notifications per hour; not sent")
        result = telegram.send_now(ctx.telegram_api, chat_id, message)
        output = f"sent to the user's Telegram chat (message_id {result.get('message_id')})"
        conn.execute("UPDATE action_log SET status = 'done', result = %s WHERE id = %s", (output, action_id))
    return output


def _schedule_create(ctx: ToolContext, args: dict[str, Any]) -> str:
    owner = _require_owner(ctx)
    task = str(args.get("task", ""))
    where = str(args.get("conversation") or "new").strip().lower()
    interval = args.get("interval_minutes")
    cron = args.get("cron")
    if where not in ("new", "current"):
        raise ToolError("conversation must be 'new' or 'current'")
    conn = ctx.conn
    with conn.transaction():
        conversation_id = ctx.event["conversation_id"]
        if where == "new":
            conversation_id = _new_conversation(conn, owner, task)
        try:
            row = schedules.create(
                conn, owner, conversation_id, task,
                cron=cron or None,
                interval_minutes=interval,
                created_by_event=ctx.event["id"],
            )
        except schedules.ScheduleError as exc:
            raise ToolError(str(exc)) from None
    return (f"created schedule #{row['id']}: {schedules.describe(row)}, first run {row['next_due_at'].isoformat()}, "
            f"conversation {conversation_id}")


def _new_conversation(conn: psycopg.Connection, owner: str, task: str) -> str:
    from agent.web import store

    conversation_id = store.new_conversation_id()
    conn.execute(
        "INSERT INTO conversations (id, owner_email, title) VALUES (%s, %s, %s)",
        (conversation_id, owner, store.make_title(f"Scheduled: {task}")),
    )
    return conversation_id


def _schedule_list(ctx: ToolContext) -> str:
    rows = schedules.list_for(ctx.conn, _require_owner(ctx))
    if not rows:
        return "no schedules"
    return "\n".join(
        f"#{r['id']}: {schedules.describe(r)}; next run {r['next_due_at'].isoformat()}; runs so far {r['runs']}; "
        f"conversation {r['conversation_id']}; task: {r['task']}"
        for r in rows
    )


def _schedule_delete(ctx: ToolContext, args: dict[str, Any]) -> str:
    try:
        schedule_id = int(args.get("schedule_id"))
    except (TypeError, ValueError):
        raise ToolError("schedule_id must be a number") from None
    if not schedules.delete(ctx.conn, _require_owner(ctx), schedule_id):
        raise ToolError(f"schedule #{schedule_id} not found")
    return f"deleted schedule #{schedule_id}"
