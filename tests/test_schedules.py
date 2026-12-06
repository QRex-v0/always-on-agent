"""Schedules: cron parsing, limits, exactly-once firing with concurrent workers, budget skips."""

import threading
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from anthropic.types import TextBlock, ToolUseBlock

from agent import config, db, schedules
from agent.sandbox import LocalSandbox
from agent.schedules import ScheduleError
from agent.worker import process_one
from aoa_helpers import FakeTelegram, add_conversation, link_chat, reset
from test_loop import FakeLLM, make_response

ALICE, BOB = "alice@example.com", "bob@example.com"
UTCZ = ZoneInfo("UTC")


@pytest.fixture
def conn():
    with db.connect(config.TEST_DATABASE_URL) as c:
        reset(c)
        yield c


@pytest.fixture(autouse=True)
def production_limits(monkeypatch):
    monkeypatch.setattr(config, "SCHEDULE_MIN_INTERVAL_MIN", 15)
    monkeypatch.setattr(config, "MAX_SCHEDULES_PER_USER", 10)
    monkeypatch.setattr(config, "SCHEDULE_TIMEZONE", "UTC")


def at(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=UTC)


# Cron
def test_cron_next():
    nxt = lambda expr, after: schedules.cron_next(schedules.parse_cron(expr), at(after), UTCZ)  # noqa: E731
    assert nxt("*/15 * * * *", "2026-12-05T10:07:30") == at("2026-12-05T10:15:00")
    assert nxt("*/15 * * * *", "2026-12-05T10:15:00") == at("2026-12-05T10:30:00")
    # 2026-12-05 is a Saturday: weekdays at 09:00 means Monday the 7th.
    assert nxt("0 9 * * 1-5", "2026-12-05T08:00:00") == at("2026-12-07T09:00:00")
    assert nxt("0 9 * * MON-FRI", "2026-12-05T08:00:00") == at("2026-12-07T09:00:00")
    assert nxt("30 23 31 12 *", "2026-12-05T00:00:00") == at("2026-12-31T23:30:00")
    # Day-of-month and day-of-week both set: either matches (the 6th is a Sunday, before the 15th).
    assert nxt("0 0 15 * 0", "2026-12-05T01:00:00") == at("2026-12-06T00:00:00")
    assert nxt("0 0 29 2 *", "2026-12-05T00:00:00") == at("2028-02-29T00:00:00")


def test_cron_in_a_timezone():
    la = ZoneInfo("America/Los_Angeles")
    assert schedules.cron_next(schedules.parse_cron("0 9 * * *"), at("2026-12-05T00:00:00"), la) == at(
        "2026-12-05T17:00:00")


@pytest.mark.parametrize("expr", ["* * * *", "60 * * * *", "*/0 * * * *", "5-1 * * * *", "0 0 30 2 *", "x * * * *"])
def test_bad_cron_is_refused(expr):
    with pytest.raises(ScheduleError):
        schedules.cron_next(schedules.parse_cron(expr), at("2026-12-05T00:00:00"), UTCZ)


# Limits
def test_minimum_interval(conn, monkeypatch):
    add_conversation(conn, "c1", ALICE)
    with pytest.raises(ScheduleError, match="minimum interval is 15 min"):
        schedules.create(conn, ALICE, "c1", "check", interval_minutes=14)
    with pytest.raises(ScheduleError, match="minimum is 15 min"):
        schedules.create(conn, ALICE, "c1", "check", cron="*/5 * * * *")
    with pytest.raises(ScheduleError, match="minimum is 15 min"):
        schedules.create(conn, ALICE, "c1", "check", cron="0,10 * * * *")
    schedules.create(conn, ALICE, "c1", "check", interval_minutes=15)
    schedules.create(conn, ALICE, "c1", "check", cron="*/15 * * * *")
    # Dev mode allows 5 minutes.
    monkeypatch.setattr(config, "SCHEDULE_MIN_INTERVAL_MIN", 5)
    schedules.create(conn, ALICE, "c1", "check", interval_minutes=5)
    with pytest.raises(ScheduleError, match="minimum interval is 5 min"):
        schedules.create(conn, ALICE, "c1", "check", interval_minutes=4)


def test_exactly_one_of_cron_or_interval(conn):
    add_conversation(conn, "c1", ALICE)
    with pytest.raises(ScheduleError, match="exactly one"):
        schedules.create(conn, ALICE, "c1", "check")
    with pytest.raises(ScheduleError, match="exactly one"):
        schedules.create(conn, ALICE, "c1", "check", cron="0 * * * *", interval_minutes=60)


def test_at_most_ten_schedules_per_user(conn):
    add_conversation(conn, "c1", ALICE)
    add_conversation(conn, "c2", BOB)
    for _ in range(10):
        schedules.create(conn, ALICE, "c1", "check", interval_minutes=60)
    with pytest.raises(ScheduleError, match="already have 10 schedules"):
        schedules.create(conn, ALICE, "c1", "check", interval_minutes=60)
    schedules.create(conn, BOB, "c2", "check", interval_minutes=60)  # per user
    # A deleted schedule frees its slot.
    first = schedules.list_for(conn, ALICE)[0]["id"]
    assert schedules.delete(conn, ALICE, first)
    schedules.create(conn, ALICE, "c1", "check", interval_minutes=60)


def test_concurrent_creates_cannot_pass_the_limit(conn):
    add_conversation(conn, "c1", ALICE)
    errors: list[Exception] = []

    def create_some():
        with db.connect(config.TEST_DATABASE_URL) as c:
            for _ in range(5):
                try:
                    schedules.create(c, ALICE, "c1", "check", interval_minutes=60)
                except ScheduleError as exc:
                    errors.append(exc)

    threads = [threading.Thread(target=create_some) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(schedules.list_for(conn, ALICE)) == 10
    assert len(errors) == 10


def test_schedules_are_owner_scoped(conn):
    add_conversation(conn, "bobs", BOB)
    with pytest.raises(ScheduleError, match="not found"):
        schedules.create(conn, ALICE, "bobs", "check", interval_minutes=60)
    row = schedules.create(conn, BOB, "bobs", "check", interval_minutes=60)
    assert not schedules.delete(conn, ALICE, row["id"])
    assert schedules.list_for(conn, ALICE) == []


# Firing
def make_due(conn, n: int, owner: str = ALICE, interval_minutes: int = 15) -> list[int]:
    add_conversation(conn, f"c-{owner}", owner)
    ids = [schedules.create(conn, owner, f"c-{owner}", f"task {i}", interval_minutes=interval_minutes)["id"]
           for i in range(n)]
    conn.execute("UPDATE schedules SET next_due_at = now() - interval '1 second'")
    return ids


def test_each_due_time_fires_exactly_once_with_two_concurrent_workers(conn, monkeypatch):
    monkeypatch.setattr(config, "MAX_SCHEDULES_PER_USER", 30)
    ids = make_due(conn, 30)
    due_before = {r["id"]: r["next_due_at"] for r in conn.execute("SELECT id, next_due_at FROM schedules")}
    start = threading.Barrier(2)
    fired: list[list] = [[], []]

    def worker(slot: int):
        with db.connect(config.TEST_DATABASE_URL) as c:
            start.wait()
            for _ in range(40):
                fired[slot].extend(schedules.tick(c, limit=3))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    runs = conn.execute("SELECT schedule_id, due_at, event_id, status FROM schedule_runs").fetchall()
    assert sorted(r["schedule_id"] for r in runs) == sorted(ids)
    assert {(r["schedule_id"], r["due_at"]) for r in runs} == set(due_before.items())
    assert len(fired[0]) + len(fired[1]) == 30
    assert fired[0] and fired[1], "both workers should have fired some schedules"
    evs = conn.execute("SELECT * FROM events ORDER BY id").fetchall()
    assert len(evs) == 30
    assert all(e["source"] == "schedule" for e in evs)
    assert {e["schedule_id"] for e in evs} == set(ids)
    # next_due_at moved to the next slot after now, keeping the phase.
    for r in conn.execute("SELECT id, next_due_at FROM schedules"):
        assert r["next_due_at"] == due_before[r["id"]] + timedelta(minutes=15)


def test_two_scheduler_threads_fire_once(conn):
    """The real scheduler loop, twice, as two worker processes would run it."""
    make_due(conn, 5)
    stop = threading.Event()
    threads = [threading.Thread(target=schedules.run_scheduler, args=(config.TEST_DATABASE_URL, stop),
                                kwargs={"tick_s": 0.01}) for _ in range(2)]
    for t in threads:
        t.start()
    deadline = datetime.now() + timedelta(seconds=5)
    while conn.execute("SELECT count(*) AS n FROM schedule_runs").fetchone()["n"] < 5 and datetime.now() < deadline:
        threading.Event().wait(0.05)
    threading.Event().wait(0.3)  # let both keep ticking a while longer
    stop.set()
    for t in threads:
        t.join()
    assert conn.execute("SELECT count(*) AS n FROM schedule_runs").fetchone()["n"] == 5
    assert conn.execute("SELECT count(*) AS n FROM events").fetchone()["n"] == 5


def test_missed_due_times_fire_once_then_resume(conn):
    (sid,) = make_due(conn, 1)
    conn.execute("UPDATE schedules SET next_due_at = now() - interval '2 hours'")
    assert len(schedules.tick(conn)) == 1
    assert len(schedules.tick(conn)) == 0
    nxt = conn.execute("SELECT next_due_at FROM schedules").fetchone()["next_due_at"]
    now = conn.execute("SELECT now() AS n").fetchone()["n"]
    assert now < nxt <= now + timedelta(minutes=15)


def test_busy_schedule_is_skipped(conn):
    make_due(conn, 1)
    schedules.tick(conn)  # its event is still pending
    conn.execute("UPDATE schedules SET next_due_at = now() - interval '1 second'")
    assert [f[2] for f in schedules.tick(conn)] == ["skipped_busy"]
    assert conn.execute("SELECT count(*) AS n FROM events").fetchone()["n"] == 1


def test_deleted_schedule_does_not_fire(conn):
    (sid,) = make_due(conn, 1)
    schedules.delete(conn, ALICE, sid)
    assert schedules.tick(conn) == []


def test_over_budget_runs_are_skipped_and_the_user_is_told_once(conn, monkeypatch):
    chat = 31337
    link_chat(conn, chat, ALICE)
    make_due(conn, 2)
    monkeypatch.setattr(config, "USER_DAILY_BUDGET_USD", 0.0)
    assert sorted(f[2] for f in schedules.tick(conn)) == ["skipped_budget", "skipped_budget"]
    conn.execute("UPDATE schedules SET next_due_at = now() - interval '1 second'")
    schedules.tick(conn)
    assert conn.execute("SELECT count(*) AS n FROM events").fetchone()["n"] == 0
    api = FakeTelegram()
    from agent import telegram

    telegram.deliver_pending(conn, api)
    assert len(api.sent) == 1 and "skipped" in api.sent[0]["text"]


def test_scheduled_turn_payload_and_no_auto_reply(conn, tmp_path):
    chat = 4040
    conversation_id = link_chat(conn, chat, ALICE)
    schedules.create(conn, ALICE, conversation_id, "check the page", interval_minutes=15)
    conn.execute("UPDATE schedules SET next_due_at = now() - interval '1 second'")
    schedules.tick(conn)
    event = conn.execute("SELECT * FROM events").fetchone()
    assert "check the page" in event["payload"] and "use notify" in event["payload"]
    api = FakeTelegram()
    llm = FakeLLM([make_response(TextBlock(type="text", text="unchanged"), stop_reason="end_turn")])
    process_one(conn, LocalSandbox(tmp_path / "ws", require_approval=False), llm, runs_dir=tmp_path,
                telegram_api=api)
    assert api.sent == []  # unchanged runs send nothing; only notify reaches the user


# The tools, through the worker
def test_schedule_tools(conn, tmp_path, monkeypatch):
    conversation_id = add_conversation(conn, "w-1", ALICE)
    link_chat(conn, 6060, ALICE)  # schedule changes are approved in Telegram (test_approvals)
    db.enqueue(conn, conversation_id, "every 15 minutes check example.com")

    def call(tool_id, name, args):
        return ToolUseBlock(type="tool_use", id=tool_id, name=name, input=args)

    llm = FakeLLM([
        make_response(call("t1", "schedule_create", {"task": "check", "interval_minutes": 15}),
                      call("t2", "schedule_create", {"task": "too often", "interval_minutes": 1}),
                      stop_reason="tool_use"),
        make_response(call("t3", "schedule_list", {}), stop_reason="tool_use"),
        make_response(TextBlock(type="text", text="ok"), stop_reason="end_turn"),
    ])
    process_one(conn, LocalSandbox(tmp_path / "ws", require_approval=False), llm, runs_dir=tmp_path)
    rows = conn.execute("SELECT tool, kind, status, result FROM action_log ORDER BY id").fetchall()
    assert [(r["tool"], r["kind"], r["status"]) for r in rows] == [
        ("schedule_create", "external", "done"),
        ("schedule_create", "external", "failed"),
        ("schedule_list", "env", "done"),
    ]
    assert "minimum interval" in rows[1]["result"]  # refused before any approval is asked for
    assert "approval requested" in rows[0]["result"]
    assert schedules.list_for(conn, ALICE) == [] and rows[2]["result"] == "no schedules"
    (req,) = conn.execute("SELECT * FROM schedule_requests").fetchall()
    assert (req["status"], req["conversation_id"], req["interval_s"]) == ("pending", None, 900)  # 'new' is the default

def test_scheduled_run_is_told_what_it_can_see(conn, tmp_path):
    chat_conversation = link_chat(conn, 4141, ALICE)
    creator = db.enqueue(conn, chat_conversation, "watch it")
    conn.execute("UPDATE events SET status = 'done' WHERE id = %s", (creator,))
    add_conversation(conn, "w-sched", ALICE, "Scheduled: watch")
    elsewhere = schedules.create(conn, ALICE, "w-sched", "watch", interval_minutes=15, created_by_event=creator)
    here = schedules.create(conn, ALICE, chat_conversation, "here", interval_minutes=15, created_by_event=creator)
    conn.execute("UPDATE schedules SET next_due_at = now() - interval '1 second'")
    schedules.tick(conn)

    systems = {}
    for _ in range(2):
        llm = FakeLLM([make_response(TextBlock(type="text", text="ok"), stop_reason="end_turn")])
        event = process_one(conn, LocalSandbox(tmp_path / "ws", require_approval=False), llm, runs_dir=tmp_path)
        systems[event["schedule_id"]] = llm.systems[0]
    environment, _, rest = systems[elsewhere["id"]].partition("You are")
    assert f"Scheduled run of schedule #{elsewhere['id']}" in environment
    assert '"Scheduled: watch" (w-sched)' in environment
    assert f'created in another conversation, "Telegram" ({chat_conversation})' in environment
    assert "not visible here" in environment
    assert "created in this conversation, so its files are here" in systems[here["id"]]

    # An ordinary turn gets no such note.
    db.enqueue(conn, chat_conversation, "hi")
    llm = FakeLLM([make_response(TextBlock(type="text", text="ok"), stop_reason="end_turn")])
    process_one(conn, LocalSandbox(tmp_path / "ws", require_approval=False), llm, runs_dir=tmp_path)
    assert "Scheduled run" not in llm.systems[0]
