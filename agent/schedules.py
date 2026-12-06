"""Schedules: cron or fixed-interval tasks that enqueue an agent turn when due.

Every worker process runs a scheduler thread. A due time fires exactly once across all of
them: the due rows are locked with FOR UPDATE SKIP LOCKED, and each firing inserts a
(schedule_id, due_at) row into schedule_runs, whose unique key refuses a second insert.
Missed due times (all workers down) are not replayed: the next tick fires once, then
moves next_due_at to the first due time after now.
"""

import logging
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import psycopg

from agent import budget, config, db, telegram

log = logging.getLogger(__name__)

TICK_S = 20.0
MAX_TASK_CHARS = 2000
_MONTHS = {m: i for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}
_DAYS = {d: i for i, d in enumerate("SUN MON TUE WED THU FRI SAT".split())}


class ScheduleError(ValueError):
    """A schedule request the user (or model) must be told about."""


@dataclass(frozen=True)
class Cron:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sunday
    any_day: bool
    any_weekday: bool

    def day_matches(self, t: datetime) -> bool:
        weekday = (t.weekday() + 1) % 7
        day_ok, weekday_ok = t.day in self.days, weekday in self.weekdays
        if self.any_day and self.any_weekday:
            return True
        if self.any_day:
            return weekday_ok
        if self.any_weekday:
            return day_ok
        return day_ok or weekday_ok  # standard cron: either restricted field may match


def _field(text: str, lo: int, hi: int, names: dict[str, int] | None = None) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        base, _, step_text = part.partition("/")
        step = 1
        if step_text:
            if not step_text.isdigit() or int(step_text) < 1:
                raise ScheduleError(f"bad step in cron field {text!r}")
            step = int(step_text)
        if base == "*":
            start, end = lo, hi
        else:
            first, _, last = base.partition("-")
            start = _value(first, lo, hi, names)
            end = _value(last, lo, hi, names) if last else (hi if step_text else start)
            if end < start:
                raise ScheduleError(f"bad range in cron field {text!r}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


def _value(text: str, lo: int, hi: int, names: dict[str, int] | None) -> int:
    if names and text.upper() in names:
        return names[text.upper()]
    if not text.isdigit() or not lo <= int(text) <= hi:
        raise ScheduleError(f"cron value {text!r} is out of range {lo}-{hi}")
    return int(text)


def parse_cron(expr: str) -> Cron:
    fields = expr.split()
    if len(fields) != 5:
        raise ScheduleError("a cron expression has 5 fields: minute hour day-of-month month day-of-week")
    minute, hour, day, month, weekday = fields
    weekdays = frozenset(d % 7 for d in _field(weekday, 0, 7, _DAYS))
    return Cron(
        minutes=_field(minute, 0, 59), hours=_field(hour, 0, 23), days=_field(day, 1, 31),
        months=_field(month, 1, 12, _MONTHS), weekdays=weekdays,
        any_day=day == "*", any_weekday=weekday == "*",
    )


def cron_next(cron: Cron, after: datetime, tz: ZoneInfo | None = None) -> datetime:
    """The first minute strictly after `after` that matches, as a UTC datetime."""
    tz = tz or ZoneInfo(config.SCHEDULE_TIMEZONE)
    t = (after.astimezone(tz) + timedelta(minutes=1)).replace(second=0, microsecond=0)
    limit = t + timedelta(days=366 * 5)
    while t < limit:
        if t.month not in cron.months:
            t = (t.replace(day=1, hour=0, minute=0) + timedelta(days=32)).replace(day=1)
        elif not cron.day_matches(t):
            t = (t + timedelta(days=1)).replace(hour=0, minute=0)
        elif t.hour not in cron.hours:
            t = (t + timedelta(hours=1)).replace(minute=0)
        elif t.minute not in cron.minutes:
            t += timedelta(minutes=1)
        else:
            return t.astimezone(UTC)
    raise ScheduleError("this cron expression never fires")


def cron_min_gap(cron: Cron, start: datetime) -> timedelta | None:
    """The shortest gap between consecutive firings over the next 8 days (None if it fires at most once)."""
    t, gaps, end = cron_next(cron, start), [], start + timedelta(days=8)
    for _ in range(3000):
        nxt = cron_next(cron, t)
        if nxt > end:
            break
        gaps.append(nxt - t)
        t = nxt
    return min(gaps) if gaps else None


def describe(row: dict[str, Any]) -> str:
    if row["interval_s"]:
        minutes = row["interval_s"] // 60
        if minutes % 1440 == 0:
            return f"every {minutes // 1440} day(s)"
        if minutes % 60 == 0:
            return f"every {minutes // 60} h"
        return f"every {minutes} min"
    return f"cron '{row['cron']}' ({config.SCHEDULE_TIMEZONE})"


def _next_due(row: dict[str, Any], now: datetime) -> datetime:
    if row["interval_s"]:
        step = timedelta(seconds=row["interval_s"])
        due = row["next_due_at"]
        # Keep the original phase: the first slot after now.
        return due + step * ((now - due) // step + 1)
    return cron_next(parse_cron(row["cron"]), now)


def check(
    conn: psycopg.Connection, task: str, *, cron: str | None = None, interval_minutes: int | None = None
) -> tuple[str, str | None, int | None, datetime]:
    """Validate a schedule spec. Returns (task, cron, interval_s, first_due_at)."""
    task = (task or "").strip()
    if not task:
        raise ScheduleError("the task is empty")
    if len(task) > MAX_TASK_CHARS:
        raise ScheduleError(f"the task is limited to {MAX_TASK_CHARS} characters")
    cron = (cron or "").strip() or None
    if (cron is None) == (interval_minutes is None):
        raise ScheduleError("give exactly one of cron or interval_minutes")
    minimum = config.SCHEDULE_MIN_INTERVAL_MIN
    now = conn.execute("SELECT now() AS now").fetchone()["now"]
    if cron is not None:
        parsed = parse_cron(cron)
        gap = cron_min_gap(parsed, now)
        if gap is not None and gap < timedelta(minutes=minimum):
            raise ScheduleError(f"this cron fires every {int(gap.total_seconds() // 60)} min; the minimum is {minimum} min")
        return task, cron, None, cron_next(parsed, now)
    if not isinstance(interval_minutes, int) or isinstance(interval_minutes, bool):
        raise ScheduleError("interval_minutes must be a whole number")
    if interval_minutes < minimum:
        raise ScheduleError(f"the minimum interval is {minimum} min")
    if interval_minutes > 60 * 24 * 31:
        raise ScheduleError("the maximum interval is 31 days")
    return task, None, interval_minutes * 60, now + timedelta(minutes=interval_minutes)


def check_room(conn: psycopg.Connection, owner_email: str) -> None:
    count = conn.execute(
        "SELECT count(*) AS n FROM schedules WHERE owner_email = %s AND deleted_at IS NULL", (owner_email,)
    ).fetchone()["n"]
    if count >= config.MAX_SCHEDULES_PER_USER:
        raise ScheduleError(
            f"you already have {count} schedules, the maximum; delete one first (schedule_list shows them)"
        )


def create(
    conn: psycopg.Connection,
    owner_email: str,
    conversation_id: str,
    task: str,
    *,
    cron: str | None = None,
    interval_minutes: int | None = None,
    created_by_event: int | None = None,
) -> dict[str, Any]:
    task, cron, interval_s, first_due = check(conn, task, cron=cron, interval_minutes=interval_minutes)
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"aoa-schedules:{owner_email}",))
        owner = budget.conversation_owner(conn, conversation_id)
        if owner != owner_email:
            raise ScheduleError(f"conversation {conversation_id} not found")
        check_room(conn, owner_email)
        row = conn.execute(
            """INSERT INTO schedules (owner_email, conversation_id, cron, interval_s, task, next_due_at, created_by_event)
               VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING *""",
            (owner_email, conversation_id, cron, interval_s, task, first_due, created_by_event),
        ).fetchone()
        db.notify_progress(conn, conversation_id, None, "schedule")
    return row


def list_for(conn: psycopg.Connection, owner_email: str) -> list[dict[str, Any]]:
    return conn.execute(
        """SELECT s.*, v.title AS conversation_title,
                  (SELECT count(*) FROM schedule_runs r WHERE r.schedule_id = s.id) AS runs,
                  (SELECT max(r.due_at) FROM schedule_runs r WHERE r.schedule_id = s.id) AS last_due_at
             FROM schedules s LEFT JOIN conversations v ON v.id = s.conversation_id
            WHERE s.owner_email = %s AND s.deleted_at IS NULL ORDER BY s.id""",
        (owner_email,),
    ).fetchall()


def delete(conn: psycopg.Connection, owner_email: str, schedule_id: int) -> bool:
    with conn.transaction():
        row = conn.execute(
            """UPDATE schedules SET deleted_at = now()
                WHERE id = %s AND owner_email = %s AND deleted_at IS NULL RETURNING conversation_id""",
            (schedule_id, owner_email),
        ).fetchone()
        if row:
            db.notify_progress(conn, row["conversation_id"], None, "schedule")
    return row is not None


def environment_note(conn: psycopg.Connection, event: dict[str, Any]) -> str | None:
    """What a scheduled run can see, for the Environment block. None for other turns.

    It names no due time, so it is the same on every run and the prompt prefix stays cacheable.
    """
    if event.get("source") != "schedule" or event.get("schedule_id") is None:
        return None
    row = conn.execute(
        """SELECT s.id, s.conversation_id, v.title, c.conversation_id AS creator_conversation, cv.title AS creator_title
             FROM schedules s LEFT JOIN conversations v ON v.id = s.conversation_id
             LEFT JOIN events c ON c.id = s.created_by_event
             LEFT JOIN conversations cv ON cv.id = c.conversation_id
            WHERE s.id = %s""",
        (event["schedule_id"],),
    ).fetchone()
    if row is None:
        return None
    here = f'"{row["title"]}" ({row["conversation_id"]})' if row["title"] else row["conversation_id"]
    lines = [
        f"- Scheduled run of schedule #{row['id']}. It runs in conversation {here}, in that conversation's own "
        "sandbox: the working directory holds only files saved by earlier turns of this conversation.",
    ]
    creator = row["creator_conversation"]
    if creator and creator != row["conversation_id"]:
        made = f'"{row["creator_title"]}" ({creator})' if row["creator_title"] else creator
        lines.append(f"- The schedule was created in another conversation, {made}. Its files and sandbox are not "
                     "visible here; do not look for files saved there.")
    elif creator:
        lines.append("- The schedule was created in this conversation, so its files are here.")
    lines.append("- To keep state between runs, save it in this working directory.")
    return "\n".join(lines)


def payload_for(row: dict[str, Any], due_at: datetime) -> str:
    local = due_at.astimezone(ZoneInfo(config.SCHEDULE_TIMEZONE))
    return (
        f"[Scheduled run of schedule #{row['id']} ({describe(row)}), due {local:%Y-%m-%d %H:%M %Z}]\n"
        f"Task: {row['task']}\n\n"
        "This turn was started by the schedule, not by a new message from the user. "
        "Your final answer is saved but not sent to anyone; to tell the user something, use notify."
    )


def budget_notice(conn: psycopg.Connection, owner_email: str, message: str) -> int | None:
    """Queue the 'over budget, skipping scheduled runs' message, once per user per budget day."""
    day = budget.day_bounds()[0].date()
    inserted = conn.execute(
        "INSERT INTO budget_notices (owner_email, day) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING day",
        (owner_email, day),
    ).fetchone()
    chat_id = telegram.owner_chat(conn, owner_email) if inserted else None
    if chat_id is None:
        return None
    return telegram.queue_message(
        conn, chat_id,
        f"Scheduled runs are being skipped: {message} This is the only notice today.",
        kind="budget", owner_email=owner_email, idem_key=f"budget:{owner_email}:{day}",
    )


def expire_requests(conn: psycopg.Connection) -> int:
    """Reject schedule change requests nobody answered in time, and tell their owners."""
    with conn.transaction():
        rows = conn.execute(
            """UPDATE schedule_requests SET status = 'expired', decided_at = now(), result = 'no answer in time'
                WHERE status = 'pending' AND expires_at <= now() RETURNING id, chat_id, owner_email"""
        ).fetchall()
        for row in rows:
            telegram.queue_message(
                conn, row["chat_id"], f"Schedule change request #{row['id']} got no answer in time, so it was rejected.",
                kind="info", owner_email=row["owner_email"], idem_key=f"schedreq-expired:{row['id']}",
            )
    return len(rows)


def tick(conn: psycopg.Connection, limit: int = 50) -> list[tuple[int, datetime, str]]:
    """Fire every due schedule once. Returns (schedule_id, due_at, outcome) for each firing."""
    fired: list[tuple[int, datetime, str]] = []
    with conn.transaction():
        now = conn.execute("SELECT now() AS now").fetchone()["now"]
        rows = conn.execute(
            """SELECT * FROM schedules WHERE deleted_at IS NULL AND next_due_at <= %s
                ORDER BY next_due_at LIMIT %s FOR UPDATE SKIP LOCKED""",
            (now, limit),
        ).fetchall()
        for row in rows:
            due = row["next_due_at"]
            run = conn.execute(
                """INSERT INTO schedule_runs (schedule_id, due_at, status) VALUES (%s, %s, 'enqueued')
                   ON CONFLICT (schedule_id, due_at) DO NOTHING RETURNING id""",
                (row["id"], due),
            ).fetchone()
            if run is not None:
                fired.append((row["id"], due, _fire(conn, row, due, run["id"])))
            conn.execute("UPDATE schedules SET next_due_at = %s WHERE id = %s", (_next_due(row, now), row["id"]))
    return fired


def _fire(conn: psycopg.Connection, row: dict[str, Any], due: datetime, run_id: int) -> str:
    owner = row["owner_email"]
    busy = conn.execute(
        "SELECT 1 FROM events WHERE schedule_id = %s AND status IN ('pending', 'running') LIMIT 1", (row["id"],)
    ).fetchone()
    if busy:
        conn.execute("UPDATE schedule_runs SET status = 'skipped_busy' WHERE id = %s", (run_id,))
        return "skipped_busy"
    message = budget.status(conn, owner).exceeded_message()
    if message:
        conn.execute("UPDATE schedule_runs SET status = 'skipped_budget' WHERE id = %s", (run_id,))
        budget_notice(conn, owner, message)
        db.notify_progress(conn, row["conversation_id"], None, "schedule")
        return "skipped_budget"
    event_id = db.enqueue(conn, row["conversation_id"], payload_for(row, due), source="schedule", schedule_id=row["id"])
    conn.execute("UPDATE schedule_runs SET event_id = %s WHERE id = %s", (event_id, run_id))
    return f"enqueued {event_id}"


def run_scheduler(
    database_url: str | None,
    stop: threading.Event,
    *,
    tick_s: float = TICK_S,
    api: telegram.TelegramAPI | None = None,
) -> None:
    """Tick until `stop` is set. Errors are logged, and the next tick tries again."""
    conn = None
    while not stop.is_set():
        try:
            if conn is None or conn.closed:
                conn = db.connect(database_url)
            expire_requests(conn)
            for schedule_id, due, outcome in tick(conn):
                log.info("schedule %s due %s: %s", schedule_id, due.isoformat(), outcome)
            if api is not None:
                telegram.deliver_pending(conn, api)
        except Exception as exc:  # noqa: BLE001 - keep the scheduler alive through database restarts
            log.error("scheduler tick failed: %s: %s", type(exc).__name__, exc)
            if conn is not None:
                conn.close()
                conn = None
        stop.wait(tick_s)
    if conn is not None:
        conn.close()
