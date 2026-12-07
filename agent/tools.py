"""Host tools: run by the worker on the host, outside the sandbox.

notify, schedule_create and schedule_delete are 'external': each call is keyed
`{tool}:{event_id}:{n}` (the n-th call of that tool in the turn). A retry of the turn that
reaches the same call finds the earlier action_log row and returns its result instead of
acting again. notify only queues an outbox row (keyed the same way, so a turn never queues one twice);
how a send with an unknown outcome is handled is the row's delivery policy (agent.delivery).
fetch and schedule_list only read, so a retry may run them again ('env').
schedule_create and schedule_delete only file a request that the user approves in Telegram (agent.approvals).
A fetch marks the turn tainted with the host it read, and its page text is not replayed to later turns
(replay_history).
"""

import logging
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import psycopg

from agent import approvals, budget, config, schedules, telegram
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
    history: list[dict[str, Any]] = field(default_factory=list)
    # Hosts whose fetch results are in this turn's context (approval messages name them).
    tainted: set[str] = field(default_factory=set)


def build(ctx: ToolContext) -> list[HostTool]:
    ctx.owner = budget.conversation_owner(ctx.conn, ctx.event["conversation_id"])
    ctx.tainted |= initial_taint(ctx.conn, ctx.event, ctx.history)
    return [
        HostTool(
            name="fetch",
            description=(
                "GET a web page and return it as text (HTML is stripped to readable text). Runs on the server, "
                "not in the sandbox. Only allowlisted domains; 10 s timeout; 2 MB cap. The output starts with "
                "url, status, content_type and sha256_16 (a hash of the text, handy for change checks). The page "
                "text is only shown in this turn; later turns see just that header, so note what you need now."
            ),
            input_schema={
                "type": "object",
                "properties": {"url": {"type": "string", "description": "http(s) URL to GET."}},
                "required": ["url"],
            },
            kind="env",
            run=lambda args, call_id: _fetch(ctx, args),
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
                "conversation: 'new' (default) runs it in its own conversation, with its own sandbox, so files "
                "saved here are not visible to the runs: put everything a run needs in the task. 'current' runs "
                "it here, with this conversation's files. "
                "This only asks: the user must approve it in Telegram before the schedule exists."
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
            description="Ask to delete one of the user's schedules by id. The user must approve it in Telegram first.",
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
    key = conn.execute("SELECT idem_key FROM action_log WHERE id = %s", (action_id,)).fetchone()["idem_key"]
    # The lock serializes one user's notifications, so concurrent turns cannot both slip under the limit.
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"aoa-notify:{owner}",))
        existing = conn.execute("SELECT id FROM telegram_outbox WHERE idem_key = %s", (key,)).fetchone()
        if existing:
            outbox_id = existing["id"]  # queued by an earlier attempt of this turn; never queued twice
        else:
            queued = conn.execute(
                """SELECT count(*) AS n FROM telegram_outbox WHERE owner_email = %s AND kind = 'notify'
                      AND created_at > now() - interval '1 hour'""",
                (owner,),
            ).fetchone()["n"]
            if queued >= config.NOTIFY_PER_HOUR:
                raise ToolError(f"rate limited: at most {config.NOTIFY_PER_HOUR} notifications per hour; not sent")
            outbox_id = telegram.queue_message(conn, chat_id, message, kind="notify", owner_email=owner,
                                               event_id=ctx.event["id"], idem_key=key)
    telegram.deliver_pending(conn, ctx.telegram_api, only_id=outbox_id)
    row = conn.execute("SELECT status, error, policy FROM telegram_outbox WHERE id = %s", (outbox_id,)).fetchone()
    if row["status"] == "sent":
        output = f"sent to the user's Telegram chat as #{outbox_id}"
    elif row["status"] == "unknown":
        output = (f"#{outbox_id}: Telegram did not confirm it, so it may or may not have arrived ({row['error']}). "
                  "It is not resent automatically; the user can check it in the Activity view.")
    elif row["status"] == "failed":
        raise ToolError(f"not sent: {row['error']}")
    else:
        output = (f"queued as #{outbox_id}; Telegram did not take it yet ({row['error']}), so it will be sent again "
                  f"(policy {row['policy']}). Do not send it again yourself.")
    conn.execute("UPDATE action_log SET status = 'done', result = %s WHERE id = %s", (output, action_id))
    return output

def _schedule_create(ctx: ToolContext, args: dict[str, Any]) -> str:
    owner = _require_owner(ctx)
    where = str(args.get("conversation") or "new").strip().lower()
    if where not in ("new", "current"):
        raise ToolError("conversation must be 'new' or 'current'")
    try:
        req = approvals.request_create(
            ctx.conn, owner, ctx.event, str(args.get("task", "")),
            cron=args.get("cron") or None, interval_minutes=args.get("interval_minutes"),
            conversation_id=ctx.event["conversation_id"] if where == "current" else None,
            tainted_domains=sorted(ctx.tainted),
        )
    except approvals.ApprovalError as exc:
        raise ToolError(str(exc)) from None
    _deliver_soon(ctx, req)
    return (f"approval requested (request #{req['id']}): the schedule ({schedules.describe(req)}) is NOT active. "
            f"The user was asked in Telegram to approve or reject it; no answer in {approvals.APPROVAL_TTL_H} h "
            "means rejected. Do not ask again unless the user says so.")


def _deliver_soon(ctx: ToolContext, req: dict[str, Any]) -> None:
    if ctx.telegram_api is None or req.get("outbox_id") is None:
        return  # the poller or the scheduler sends it
    try:
        telegram.deliver_pending(ctx.conn, ctx.telegram_api, only_id=req["outbox_id"])
    except (psycopg.Error, telegram.TelegramError) as exc:
        log.warning("approval request %s: send failed, left queued: %s", req["id"], exc)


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
    try:
        req = approvals.request_delete(ctx.conn, _require_owner(ctx), ctx.event, schedule_id, sorted(ctx.tainted))
    except approvals.ApprovalError as exc:
        raise ToolError(str(exc)) from None
    _deliver_soon(ctx, req)
    return (f"approval requested (request #{req['id']}): schedule #{schedule_id} is NOT deleted yet. The user was "
            f"asked in Telegram to approve or reject; no answer in {approvals.APPROVAL_TTL_H} h means rejected.")


def _fetch(ctx: ToolContext, args: dict[str, Any]) -> str:
    url = str(args.get("url", ""))
    # Tainted before the request: even an error can carry text chosen by the server (a redirect target).
    _taint(ctx, _host(url))
    result = fetch_url(url)
    _taint(ctx, _host(result.url))
    return result.render()

REPLAYED_PAGE_NOTE = ("[Page text from an earlier turn, left out: web pages are untrusted, so a page's text is only "
                      "shown in the turn that fetched it. Fetch the URL again if you need it.]")


def replay_history(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Earlier turns as the next turn sees them: fetched page text is left out.

    A page's instructions would otherwise be re-read by every later turn of the conversation,
    scheduled runs included, long after the turn that read it. The stored messages keep the text;
    only the replay drops it, keeping the result's header (url, status, sha256_16), so the
    conversation still says which page was read and the taint it carries is unchanged.
    """
    fetch_ids = {
        block.get("id")
        for message in history
        if message.get("role") == "assistant" and isinstance(message.get("content"), list)
        for block in message["content"]
        if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "fetch"
    }
    if not fetch_ids:
        return history
    out = []
    for message in history:
        content = message.get("content")
        if message.get("role") == "user" and isinstance(content, list):
            kept = [_without_page(b) if _is_fetch_result(b, fetch_ids) else b for b in content]
            if kept != content:
                message = {**message, "content": kept}
        out.append(message)
    return out


def _is_fetch_result(block: Any, fetch_ids: set[Any]) -> bool:
    return (isinstance(block, dict) and block.get("type") == "tool_result"
            and block.get("tool_use_id") in fetch_ids and not block.get("is_error"))


def _without_page(block: dict[str, Any]) -> dict[str, Any]:
    content = block.get("content")
    header = content.split("\n\n", 1)[0] if isinstance(content, str) else ""
    return {**block, "content": f"{header}\n\n{REPLAYED_PAGE_NOTE}" if header else REPLAYED_PAGE_NOTE}


def _host(url: str) -> str | None:
    try:
        host = urlsplit(url.strip()).hostname
    except ValueError:
        return None
    return host.rstrip(".").lower() if host else None


def _taint(ctx: ToolContext, host: str | None) -> None:
    if host is None or host in ctx.tainted:
        return
    ctx.tainted.add(host)
    ctx.conn.execute(
        """UPDATE events SET tainted_domains = ARRAY(SELECT DISTINCT d FROM unnest(tainted_domains || %s::text[]) d
                                                      ORDER BY d) WHERE id = %s""",
        ([host], ctx.event["id"]),
    )


def initial_taint(conn: psycopg.Connection, event: dict[str, Any], history: list[dict[str, Any]]) -> set[str]:
    """Domains whose fetch results are already in the turn's context: its history, and earlier attempts."""
    hosts: set[str] = set()
    for message in history:
        content = message.get("content")
        if message.get("role") != "assistant" or not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "fetch":
                if host := _host(str((block.get("input") or {}).get("url", ""))):
                    hosts.add(host)
    rows = conn.execute(
        """SELECT DISTINCT unnest(tainted_domains) AS d FROM events
            WHERE conversation_id = %s AND (status = 'done' OR id = %s)""",
        (event["conversation_id"], event["id"]),
    ).fetchall()
    return hosts | {r["d"] for r in rows}
