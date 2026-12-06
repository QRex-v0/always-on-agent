"""Budgets, progress notifications, and streamed text in the worker. FakeLLM only: no API calls."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from threading import Event

import psycopg
import pytest
from anthropic.types import TextBlock

from agent import budget, config, db
from agent.budget import BudgetExceededError, Prices
from agent.sandbox import LocalSandbox
from agent.worker import process_one
from test_loop import FakeLLM, bash_call, make_response


@pytest.fixture
def conn():
    with db.connect(config.TEST_DATABASE_URL) as c:
        db.apply_schema(c)
        c.execute("TRUNCATE llm_calls, action_log, messages, events, conversations RESTART IDENTITY CASCADE")
        yield c


@pytest.fixture
def sandbox(tmp_path):
    return LocalSandbox(tmp_path / "ws", require_approval=False)


def add_conversation(conn, conversation_id: str, owner: str) -> None:
    conn.execute(
        "INSERT INTO conversations (id, owner_email, title) VALUES (%s, %s, 'test')", (conversation_id, owner)
    )


def add_spend(conn, conversation_id: str, usd: float) -> None:
    """An already finished event on the conversation that cost `usd`."""
    event_id = conn.execute(
        "INSERT INTO events (conversation_id, payload, status) VALUES (%s, 'old', 'done') RETURNING id",
        (conversation_id,),
    ).fetchone()["id"]
    conn.execute(
        "INSERT INTO llm_calls (event_id, step_no, model, input_tokens, output_tokens, cost_usd) "
        "VALUES (%s, 1, 'fake-model', 0, 0, %s)",
        (event_id, usd),
    )


def text_response(text: str, **kw) -> object:
    return make_response(TextBlock(type="text", text=text), stop_reason="end_turn", **kw)


# Pricing and the budget day
def test_call_cost_uses_all_four_token_prices():
    prices = Prices(input=2.0, output=10.0, cache_write=2.5, cache_read=0.1)
    assert budget.call_cost_usd(1_000_000, 0, 0, 0, prices) == pytest.approx(2.0)
    assert budget.call_cost_usd(1000, 500, 2000, 10_000, prices) == pytest.approx(
        (1000 * 2 + 500 * 10 + 2000 * 2.5 + 10_000 * 0.1) / 1e6
    )


def test_day_bounds_follow_the_configured_timezone():
    now = datetime(2026, 12, 5, 7, 30, tzinfo=UTC)  # 23:30 on Dec 4 in Los Angeles
    start, end = budget.day_bounds(now, "America/Los_Angeles")
    assert start.isoformat() == "2026-12-04T00:00:00-08:00"
    assert end.isoformat() == "2026-12-05T00:00:00-08:00"
    start, end = budget.day_bounds(now, "UTC")
    assert (start.day, end.day) == (5, 6)


def test_day_bounds_across_a_dst_change_end_at_midnight():
    # 2026-11-01 is 25 hours long in Los Angeles.
    start, end = budget.day_bounds(datetime(2026, 11, 1, 12, tzinfo=UTC), "America/Los_Angeles")
    assert (end.hour, end.minute, end.day) == (0, 0, 2)
    # Same-tzinfo subtraction is wall-clock in Python, so compare in UTC.
    assert (end.astimezone(UTC) - start.astimezone(UTC)).total_seconds() == 25 * 3600


def test_spend_is_counted_per_owner_and_globally(conn):
    add_conversation(conn, "a1", "alice@example.com")
    add_conversation(conn, "b1", "bob@example.com")
    add_spend(conn, "a1", 0.30)
    add_spend(conn, "a1", 0.20)
    add_spend(conn, "b1", 0.05)
    add_spend(conn, "cli-conversation", 0.01)  # no owner: counts only globally
    start, _ = budget.day_bounds()
    assert budget.spent_since(conn, start, "alice@example.com") == pytest.approx(0.50)
    assert budget.spent_since(conn, start, "bob@example.com") == pytest.approx(0.05)
    assert budget.spent_since(conn, start, None) == pytest.approx(0.56)


def test_spend_before_today_is_not_counted(conn):
    add_conversation(conn, "a1", "alice@example.com")
    add_spend(conn, "a1", 5.0)
    conn.execute("UPDATE llm_calls SET created_at = now() - interval '2 days'")
    start, _ = budget.day_bounds()
    assert budget.spent_since(conn, start, "alice@example.com") == 0


def test_rows_without_cost_are_priced_from_tokens(conn, monkeypatch):
    monkeypatch.setattr(config, "PRICE_INPUT_PER_MTOK", 2.0)
    monkeypatch.setattr(config, "PRICE_OUTPUT_PER_MTOK", 10.0)
    event_id = db.enqueue(conn, "legacy", "x")
    conn.execute(
        "INSERT INTO llm_calls (event_id, step_no, input_tokens, output_tokens) VALUES (%s, 1, 1000000, 100000)",
        (event_id,),
    )
    start, _ = budget.day_bounds()
    assert budget.spent_since(conn, start) == pytest.approx(3.0)


def test_exceeded_message_names_the_budget_and_reset(conn, monkeypatch):
    monkeypatch.setattr(config, "USER_DAILY_BUDGET_USD", 0.50)
    monkeypatch.setattr(config, "GLOBAL_DAILY_BUDGET_USD", 10.0)
    add_conversation(conn, "a1", "alice@example.com")
    add_spend(conn, "a1", 0.50)
    status = budget.status(conn, "alice@example.com")
    message = status.exceeded_message()
    assert message.startswith("You've used $0.50 of your $0.50 daily budget. It resets at 00:00 UTC (in ")
    assert status.left == 0
    assert budget.status(conn, "bob@example.com").exceeded_message() is None

    monkeypatch.setattr(config, "GLOBAL_DAILY_BUDGET_USD", 0.40)
    assert "shared daily budget for all users ($0.40) is used up" in budget.status(conn, "bob@example.com").exceeded_message()


# Budget enforcement in the worker
def test_worker_refuses_the_first_model_call_when_over_budget(conn, sandbox, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "USER_DAILY_BUDGET_USD", 0.10)
    add_conversation(conn, "a1", "alice@example.com")
    add_spend(conn, "a1", 0.10)
    event_id = db.enqueue(conn, "a1", "hello")
    llm = FakeLLM([text_response("should not be called")])

    process_one(conn, sandbox, llm, runs_dir=tmp_path)

    assert llm.calls == []
    row = conn.execute("SELECT * FROM events WHERE id = %s", (event_id,)).fetchone()
    # Failed at once: no retries, because nothing changes until the budget day rolls over.
    assert (row["status"], row["attempts"], row["stop_reason"]) == ("failed", 1, "budget")
    assert row["error"].startswith("You've used $0.10 of your $0.10 daily budget.")


def test_worker_stops_mid_turn_when_the_budget_runs_out(conn, sandbox, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "USER_DAILY_BUDGET_USD", 0.15)
    monkeypatch.setattr(config, "PRICE_INPUT_PER_MTOK", 1000.0)  # 100 input tokens = $0.10
    add_conversation(conn, "a1", "alice@example.com")
    event_id = db.enqueue(conn, "a1", "loop forever")
    llm = FakeLLM(
        [
            make_response(bash_call("toolu_1", "true"), stop_reason="tool_use", input_tokens=100),
            make_response(bash_call("toolu_2", "true"), stop_reason="tool_use", input_tokens=100),
        ]
    )

    process_one(conn, sandbox, llm, runs_dir=tmp_path)

    assert len(llm.calls) == 1  # the check before the second call stopped the turn
    row = conn.execute("SELECT status, stop_reason FROM events WHERE id = %s", (event_id,)).fetchone()
    assert (row["status"], row["stop_reason"]) == ("failed", "budget")
    (call,) = db.conversation_llm_calls(conn, "a1")
    assert call["cost_usd"] == Decimal("0.100050")  # 100 in at $1000/M + 5 out at $10/M


def test_global_budget_applies_to_conversations_without_an_owner(conn, sandbox, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GLOBAL_DAILY_BUDGET_USD", 0.01)
    add_spend(conn, "other", 0.02)
    event_id = db.enqueue(conn, "cli", "hi")
    process_one(conn, sandbox, FakeLLM([]), runs_dir=tmp_path)
    assert conn.execute("SELECT stop_reason FROM events WHERE id = %s", (event_id,)).fetchone()["stop_reason"] == "budget"


@pytest.mark.parametrize("cap,allowed", [(0.21, True), (0.15, False)])
def test_concurrent_reservations(conn, tmp_path, monkeypatch, cap, allowed):
    monkeypatch.setattr(config, "GLOBAL_DAILY_BUDGET_USD", cap)
    monkeypatch.setattr(config, "PRICE_INPUT_PER_MTOK", 1000.0)
    for name in ("alice", "bob"):
        add_conversation(conn, name, f"{name}@example.com")
    db.enqueue(conn, "alice", "first")
    second_id = db.enqueue(conn, "bob", "second")
    calling, release = Event(), Event()

    class HeldLLM(FakeLLM):
        def complete(self, system, messages, tools):
            calling.set()
            assert release.wait(timeout=10)
            return super().complete(system, messages, tools)

    first = HeldLLM([text_response("ok", input_tokens=100)])
    second = FakeLLM([text_response("ok", input_tokens=100)])

    def process(model, workspace):
        with db.connect(config.TEST_DATABASE_URL) as worker_conn:
            process_one(worker_conn, LocalSandbox(workspace, require_approval=False), model, runs_dir=tmp_path)

    with ThreadPoolExecutor(max_workers=2) as workers:
        one = workers.submit(process, first, tmp_path / "a")
        try:
            assert calling.wait(timeout=5)
            workers.submit(process, second, tmp_path / "b").result(timeout=5)
            assert bool(second.calls) == allowed
            assert budget.status(conn, None).global_spent <= cap
            assert conn.execute("SELECT count(*) AS n FROM llm_calls WHERE reserved").fetchone()["n"] == 1
        finally:
            release.set()
        one.result(timeout=5)

    assert conn.execute("SELECT stop_reason FROM events WHERE id = %s", (second_id,)).fetchone()[
        "stop_reason"
    ] == ("end_turn" if allowed else "budget")
    assert conn.execute("SELECT count(*) AS n FROM llm_calls WHERE reserved").fetchone()["n"] == 0


def test_interrupted_stream_keeps_reservation(conn, sandbox, tmp_path):
    class Interrupted(FakeLLM):
        streams_text = True

        def complete(self, system, messages, tools, on_text=None):
            on_text("partial")
            raise RuntimeError("stream interrupted")

    event_id = db.enqueue(conn, "interrupted", "hello")
    process_one(conn, sandbox, Interrupted([text_response("unused")]), runs_dir=tmp_path)
    row = conn.execute("SELECT reserved, cost_usd FROM llm_calls WHERE event_id = %s", (event_id,)).fetchone()
    assert row["reserved"] and row["cost_usd"] > 0
    assert budget.status(conn, None).global_spent == float(row["cost_usd"])


# Per-attempt rows, stored text, cost
def test_llm_calls_and_actions_record_attempt_text_and_cost(conn, sandbox, tmp_path):
    event_id = db.enqueue(conn, "t1", "go")
    llm = FakeLLM(
        [
            make_response(
                TextBlock(type="text", text="Running it."), bash_call("toolu_1", "echo hi"), stop_reason="tool_use"
            ),
            text_response("All done."),
        ]
    )
    process_one(conn, sandbox, llm, runs_dir=tmp_path)

    calls = db.conversation_llm_calls(conn, "t1")
    assert [(c["attempt"], c["text"]) for c in calls] == [(1, "Running it."), (1, "All done.")]
    assert all(c["cost_usd"] > 0 for c in calls)
    (action,) = db.conversation_actions(conn, "t1")
    assert action["attempt"] == 1
    row = conn.execute("SELECT stop_reason FROM events WHERE id = %s", (event_id,)).fetchone()
    assert row["stop_reason"] == "end_turn"


# Progress notifications
def collect(listener) -> list[dict]:
    return [json.loads(n.payload) for n in listener.notifies(timeout=0.5)]


def test_turn_changes_are_announced_in_order(conn, sandbox, tmp_path):
    with psycopg.connect(config.TEST_DATABASE_URL, autocommit=True) as listener:
        listener.execute(f"LISTEN {db.PROGRESS_CHANNEL}")
        event_id = db.enqueue(conn, "t1", "go")
        llm = FakeLLM([make_response(bash_call("toolu_1", "true"), stop_reason="tool_use"), text_response("ok")])
        process_one(conn, sandbox, llm, runs_dir=tmp_path)
        notes = collect(listener)

    assert {(n["c"], n["e"]) for n in notes} == {("t1", event_id)}
    assert [n["k"] for n in notes] == [
        "enqueued", "claimed", "step", "model", "tool_start", "tool_end", "step", "model", "done",
    ]


def test_sandbox_wake_and_sleep_are_recorded_and_announced(conn, tmp_path):
    from agent.sandbox import WakeResult

    class Lifecycle(LocalSandbox):
        def ensure_running(self):
            return WakeResult(7, "started")

        def hibernate(self, mode=None):
            states.append(conn.execute("SELECT sandbox_state FROM conversations").fetchone()["sandbox_state"])

    states: list[str] = []
    add_conversation(conn, "a1", "alice@example.com")
    with psycopg.connect(config.TEST_DATABASE_URL, autocommit=True) as listener:
        listener.execute(f"LISTEN {db.PROGRESS_CHANNEL}")
        db.enqueue(conn, "a1", "hi")
        process_one(
            conn, lambda _c: Lifecycle(tmp_path / "ws", require_approval=False), FakeLLM([text_response("x")]),
            runs_dir=tmp_path, hibernate_mode="stop",
        )
        kinds = [n["k"] for n in collect(listener)]

    assert states == ["awake"]  # awake while the turn ran
    assert conn.execute("SELECT sandbox_state FROM conversations").fetchone()["sandbox_state"] == "asleep"
    assert kinds[:3] == ["enqueued", "claimed", "wake"]
    assert kinds[-2:] == ["done", "sandbox"]


def test_failed_attempt_is_announced_as_retry(conn, sandbox, tmp_path):
    class Failing:
        def complete(self, system, messages, tools):
            raise ConnectionError("model unavailable")

    with psycopg.connect(config.TEST_DATABASE_URL, autocommit=True) as listener:
        listener.execute(f"LISTEN {db.PROGRESS_CHANNEL}")
        db.enqueue(conn, "t1", "go")
        process_one(conn, sandbox, Failing(), runs_dir=tmp_path)
        kinds = [n["k"] for n in collect(listener)]
    assert kinds == ["enqueued", "claimed", "step", "retry"]


class StreamingFakeLLM(FakeLLM):
    streams_text = True

    def complete(self, system, messages, tools, on_text=None):
        response = super().complete(system, messages, tools)
        for block in response.raw.content:
            if block.type == "text" and on_text:
                for i in range(0, len(block.text), 7):
                    on_text(block.text[i : i + 7])
        return response


def test_streamed_text_is_announced_as_deltas(conn, sandbox, tmp_path, monkeypatch):
    monkeypatch.setattr("agent.worker.DELTA_FLUSH_S", 0.0)  # flush every delta
    long_text = "word " * 400  # 2000 chars
    with psycopg.connect(config.TEST_DATABASE_URL, autocommit=True) as listener:
        listener.execute(f"LISTEN {db.PROGRESS_CHANNEL}")
        db.enqueue(conn, "t1", "go")
        process_one(conn, sandbox, StreamingFakeLLM([text_response(long_text)]), runs_dir=tmp_path)
        notes = collect(listener)

    deltas = [n for n in notes if n["k"] == "delta"]
    assert len(deltas) > 1
    assert {d["step"] for d in deltas} == {1}
    assert "".join(d["text"] for d in deltas) == long_text
    assert max(len(json.dumps(n).encode()) for n in notes) < 8000
    kinds = [n["k"] for n in notes]
    assert kinds.index("model") > max(i for i, k in enumerate(kinds) if k == "delta")


def test_models_without_streaming_get_no_on_text_argument(conn, sandbox, tmp_path):
    # FakeLLM.complete takes no on_text parameter; the turn must still work.
    db.enqueue(conn, "t1", "go")
    assert process_one(conn, sandbox, FakeLLM([text_response("fine")]), runs_dir=tmp_path)["status"] == "running"
    assert db.conversation_llm_calls(conn, "t1")[0]["text"] == "fine"
