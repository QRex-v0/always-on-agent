"""Worker and queue tests against TEST_DATABASE_URL. FakeLLM only: no API calls."""

import threading
import time
from typing import Any

import anthropic
import httpx2
import psycopg
import pytest
from anthropic.types import TextBlock, ToolUseBlock

from agent import config, db
from agent.llm import LLMResponse
from agent.sandbox import DockerError, ExecResult, LocalSandbox
from agent.worker import process_one, run_forever
from test_loop import FakeLLM, bash_call, make_response


@pytest.fixture
def conn():
    with db.connect(config.TEST_DATABASE_URL) as c:
        db.apply_schema(c)
        c.execute("TRUNCATE llm_calls, action_log, messages, events RESTART IDENTITY CASCADE")
        yield c


@pytest.fixture
def sandbox(tmp_path):
    return LocalSandbox(tmp_path / "ws", require_approval=False)


def text_response(text: str) -> LLMResponse:
    return make_response(TextBlock(type="text", text=text), stop_reason="end_turn")


def event_row(conn, event_id: int) -> dict[str, Any]:
    return conn.execute("SELECT * FROM events WHERE id = %s", (event_id,)).fetchone()


def insert_event(conn, conversation_id: str, status: str, attempts: int, lease_offset_s: float | None) -> int:
    return conn.execute(
        """
        INSERT INTO events (conversation_id, payload, status, attempts, lease_until)
        VALUES (%s, 'stuck', %s, %s, CASE WHEN %s::float8 IS NULL THEN NULL
                                          ELSE now() + make_interval(secs => %s::float8) END)
        RETURNING id
        """,
        (conversation_id, status, attempts, lease_offset_s, lease_offset_s),
    ).fetchone()["id"]


class FailingLLM:
    def complete(self, system, messages, tools):
        raise ConnectionError("model unavailable")


def test_schema_is_idempotent(conn):
    db.apply_schema(conn)
    db.apply_schema(conn)


# (a)
def test_second_event_sees_first_events_history(conn, sandbox, tmp_path):
    first = db.enqueue(conn, "t1", "my name is Ada")
    assert process_one(conn, sandbox, FakeLLM([text_response("Hi Ada")]), runs_dir=tmp_path)["id"] == first

    second = db.enqueue(conn, "t1", "what is my name?")
    llm = FakeLLM([text_response("Ada")])
    assert process_one(conn, sandbox, llm, runs_dir=tmp_path)["id"] == second

    assert llm.calls[0] == [
        {"role": "user", "content": "my name is Ada"},
        {"role": "assistant", "content": [{"type": "text", "text": "Hi Ada"}]},
        {"role": "user", "content": "what is my name?"},
    ]
    rows = db.conversation_messages(conn, "t1")
    assert [(r["seq"], r["role"], r["event_id"]) for r in rows] == [
        (0, "user", first),
        (1, "assistant", first),
        (2, "user", second),
        (3, "assistant", second),
    ]
    assert {event_row(conn, i)["status"] for i in (first, second)} == {"done"}
    assert event_row(conn, second)["finished_at"] is not None


def test_tool_calls_are_logged_intent_before_execution(conn, tmp_path):
    seen_during_exec: list[tuple[str, int | None]] = []

    class SpySandbox(LocalSandbox):
        def exec(self, cmd: str, timeout_s: int = 60) -> ExecResult:
            # A separate connection sees only committed rows, as a crash recovery would.
            with db.connect(config.TEST_DATABASE_URL) as other:
                row = other.execute("SELECT status, exec_ms FROM action_log").fetchone()
            seen_during_exec.append((row["status"], row["exec_ms"]))
            return super().exec(cmd, timeout_s)

    event_id = db.enqueue(conn, "t1", "say hi")
    llm = FakeLLM([make_response(bash_call("toolu_1", "echo hi"), stop_reason="tool_use"), text_response("done")])
    process_one(conn, SpySandbox(tmp_path / "ws", require_approval=False), llm, runs_dir=tmp_path)

    assert seen_during_exec == [("intent", None)]
    (row,) = conn.execute("SELECT * FROM action_log").fetchall()
    assert row["event_id"] == event_id
    assert (row["kind"], row["tool"], row["status"], row["step_no"]) == ("env", "bash", "done", 1)
    assert row["idem_key"] == f"{event_id}:1:toolu_1"
    assert row["args"] == {"command": "echo hi"}
    assert row["model_output"]["tool_calls"][0]["id"] == "toolu_1"
    assert "hi" in row["result"]
    assert row["exec_ms"] is not None and row["wall_ms"] is not None
    assert row["exec_ms"] <= row["wall_ms"]


def test_action_log_exec_ms_excludes_approval_wait(conn, tmp_path):
    def slow_yes(_prompt: str) -> str:
        time.sleep(0.3)
        return "y"

    db.enqueue(conn, "t1", "run true")
    llm = FakeLLM([make_response(bash_call("toolu_1", "true"), stop_reason="tool_use"), text_response("ok")])
    process_one(conn, LocalSandbox(tmp_path / "ws", input_fn=slow_yes), llm, runs_dir=tmp_path)

    row = conn.execute("SELECT exec_ms, wall_ms FROM action_log").fetchone()
    assert row["wall_ms"] >= 300
    assert row["exec_ms"] < 200


def test_failed_tool_is_logged_as_failed(conn, sandbox, tmp_path):
    db.enqueue(conn, "t1", "read outside")
    llm = FakeLLM(
        [
            make_response(
                ToolUseBlock(type="tool_use", id="toolu_1", name="read_file", input={"path": "../x"}),
                stop_reason="tool_use",
            ),
            text_response("can't"),
        ]
    )
    process_one(conn, sandbox, llm, runs_dir=tmp_path)
    row = conn.execute("SELECT status, result FROM action_log").fetchone()
    assert row["status"] == "failed"
    assert "PathOutsideSandboxError" in row["result"]


# (b)
def test_running_event_with_expired_lease_is_reclaimed(conn):
    live = insert_event(conn, "t-live", "running", 1, lease_offset_s=60)
    expired = insert_event(conn, "t-expired", "running", 1, lease_offset_s=-1)

    claimed = db.claim_event(conn, lease_s=30)

    assert claimed["id"] == expired
    assert claimed["status"] == "running"
    assert claimed["attempts"] == 2
    lease_left = conn.execute("SELECT lease_until - now() AS left FROM events WHERE id = %s", (expired,)).fetchone()
    assert 25 < lease_left["left"].total_seconds() <= 30
    assert db.claim_event(conn) is None  # the live lease is still held
    assert event_row(conn, live)["attempts"] == 1


# (c)
def test_event_fails_after_three_attempts(conn, sandbox, tmp_path):
    event_id = db.enqueue(conn, "t1", "hello")

    statuses = []
    for _ in range(3):
        assert process_one(conn, sandbox, FailingLLM(), runs_dir=tmp_path)["id"] == event_id
        statuses.append(event_row(conn, event_id)["status"])

    assert statuses == ["pending", "pending", "failed"]
    row = event_row(conn, event_id)
    assert row["attempts"] == 3
    assert row["finished_at"] is not None
    assert row["error"] == "ConnectionError: model unavailable"
    assert process_one(conn, sandbox, FailingLLM(), runs_dir=tmp_path) is None
    assert db.conversation_messages(conn, "t1") == []


def test_expired_lease_on_last_attempt_is_marked_failed(conn):
    event_id = insert_event(conn, "t1", "running", 3, lease_offset_s=-1)
    live = insert_event(conn, "t2", "running", 3, lease_offset_s=60)

    assert db.claim_event(conn) is None
    assert db.fail_exhausted(conn) == [event_id]
    assert event_row(conn, event_id)["status"] == "failed"
    assert event_row(conn, live)["status"] == "running"


# (d)
def test_concurrent_claims_take_each_event_exactly_once():
    with db.connect(config.TEST_DATABASE_URL) as setup:
        db.apply_schema(setup)
        setup.execute("TRUNCATE llm_calls, action_log, messages, events RESTART IDENTITY CASCADE")
        event_ids = {db.enqueue(setup, f"conversation-{i}", f"event {i}") for i in range(20)}

    barrier = threading.Barrier(2)
    claimed: list[list[int]] = [[], []]
    errors: list[BaseException] = []

    def worker(slot: int) -> None:
        try:
            with db.connect(config.TEST_DATABASE_URL) as c:
                barrier.wait()
                for _ in range(50):
                    event = db.claim_event(c)
                    if event is not None:
                        claimed[slot].append(event["id"])
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(slot,)) for slot in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == []
    all_claims = claimed[0] + claimed[1]
    assert len(all_claims) == 20
    assert set(all_claims) == event_ids


def test_events_on_one_conversation_are_claimed_in_order_one_at_a_time(conn):
    first = db.enqueue(conn, "t1", "one")
    second = db.enqueue(conn, "t1", "two")
    other = db.enqueue(conn, "t2", "other")

    assert db.claim_event(conn)["id"] == first
    assert db.claim_event(conn)["id"] == other  # t1's second event waits for the first
    assert db.claim_event(conn) is None

    conn.execute("UPDATE events SET status = 'failed' WHERE id = %s", (first,))
    assert db.claim_event(conn)["id"] == second  # a failed event does not block its conversation


# (e)
def test_enqueue_notifies_listener_within_two_seconds(conn):
    with psycopg.connect(config.TEST_DATABASE_URL, autocommit=True) as listener:
        listener.execute(f"LISTEN {db.NOTIFY_CHANNEL}")

        started = time.monotonic()
        db.enqueue(conn, "t1", "wake up")
        notifications = list(listener.notifies(timeout=2, stop_after=1))
        elapsed = time.monotonic() - started

    assert len(notifications) == 1
    assert notifications[0].channel == db.NOTIFY_CHANNEL
    assert elapsed < 2


def test_notify_is_not_delivered_when_enqueue_rolls_back(conn):
    with psycopg.connect(config.TEST_DATABASE_URL, autocommit=True) as listener:
        listener.execute(f"LISTEN {db.NOTIFY_CHANNEL}")
        with pytest.raises(psycopg.errors.NotNullViolation):
            db.enqueue(conn, None, "no conversation")  # type: ignore[arg-type]
        assert list(listener.notifies(timeout=0.5, stop_after=1)) == []


def test_worker_loop_wakes_on_notification(conn, sandbox, tmp_path, caplog):
    db.enqueue(conn, "t1", "queued before start")
    llm = FakeLLM([text_response("first"), text_response("second")])
    stop = threading.Event()
    errors: list[BaseException] = []

    def loop_worker() -> None:
        try:
            with db.connect(config.TEST_DATABASE_URL) as work, db.connect(config.TEST_DATABASE_URL) as listen:
                # The poll interval is far longer than the test, so only a notification can wake it.
                run_forever(work, listen, sandbox, llm, poll_interval_s=10, stop=stop, runs_dir=tmp_path)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)

    caplog.set_level("INFO", logger="agent.worker")
    thread = threading.Thread(target=loop_worker)
    thread.start()
    try:
        _wait_for(lambda: event_row(conn, 1)["status"] == "done")
        second = db.enqueue(conn, "t1", "queued while listening")
        _wait_for(lambda: event_row(conn, second)["status"] == "done")
    finally:
        stop.set()
        conn.execute(f"NOTIFY {db.NOTIFY_CHANNEL}")  # wake the loop so it sees the stop flag
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert errors == []
    assert "startup: processed 1 event(s)" in caplog.text
    assert "wake-up from notification: processed 1 event(s)" in caplog.text
    assert [m["role"] for m in db.conversation_messages(conn, "t1")] == ["user", "assistant"] * 2


def test_worker_loop_falls_back_to_polling(conn, sandbox, tmp_path, caplog):
    caplog.set_level("INFO", logger="agent.worker")
    with db.connect(config.TEST_DATABASE_URL) as listen:
        run_forever(conn, listen, sandbox, FakeLLM([]), poll_interval_s=0.2, stop=_StopAfterOneCycle())
    assert "wake-up from fallback poll: processed 0 event(s)" in caplog.text


class _StopAfterOneCycle(threading.Event):
    """Reads as unset on the first check and set afterwards, so the loop body runs once."""

    def __init__(self) -> None:
        super().__init__()
        self._checks = 0

    def is_set(self) -> bool:
        self._checks += 1
        return self._checks > 1


def _wait_for(predicate, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting for condition"
        time.sleep(0.05)


# Cost accounting: one llm_calls row per model call
def test_every_model_call_is_recorded_including_the_final_one(conn, sandbox, tmp_path):
    event_id = db.enqueue(conn, "t1", "two steps")
    llm = FakeLLM(
        [
            make_response(bash_call("toolu_1", "true"), stop_reason="tool_use", input_tokens=100, output_tokens=10),
            make_response(bash_call("toolu_2", "true"), stop_reason="tool_use", input_tokens=200, output_tokens=20),
            make_response(
                TextBlock(type="text", text="done"),
                stop_reason="end_turn",
                input_tokens=300,
                output_tokens=30,
                cache_read_input_tokens=250,
            ),
        ]
    )
    process_one(conn, sandbox, llm, runs_dir=tmp_path)

    calls = db.conversation_llm_calls(conn, "t1")
    assert [(c["event_id"], c["step_no"], c["stop_reason"]) for c in calls] == [
        (event_id, 1, "tool_use"),
        (event_id, 2, "tool_use"),
        (event_id, 3, "end_turn"),
    ]
    assert [c["input_tokens"] for c in calls] == [100, 200, 300]
    assert calls[2]["cache_read_input_tokens"] == 250
    assert {c["model"] for c in calls} == {"fake-model"}
    assert all(c["latency_ms"] is not None for c in calls)
    assert db.conversation_token_totals(conn, "t1") == {
        "input_tokens": 600,
        "output_tokens": 60,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 250,
    }


def test_step_with_two_tool_calls_is_counted_once(conn, sandbox, tmp_path):
    event_id = db.enqueue(conn, "t1", "two tools at once")
    llm = FakeLLM(
        [
            make_response(
                bash_call("toolu_1", "echo a"),
                bash_call("toolu_2", "echo b"),
                stop_reason="tool_use",
                input_tokens=100,
                output_tokens=10,
            ),
            make_response(TextBlock(type="text", text="ok"), stop_reason="end_turn", input_tokens=7, output_tokens=3),
        ]
    )
    process_one(conn, sandbox, llm, runs_dir=tmp_path)

    actions = db.conversation_actions(conn, "t1")
    assert [(a["step_no"], a["idem_key"]) for a in actions] == [
        (1, f"{event_id}:1:toolu_1"),
        (1, f"{event_id}:1:toolu_2"),
    ]
    step_one_calls = [c for c in db.conversation_llm_calls(conn, "t1") if c["step_no"] == 1]
    assert len(step_one_calls) == 1
    totals = db.conversation_token_totals(conn, "t1")
    assert (totals["input_tokens"], totals["output_tokens"]) == (107, 13)

    # Joining on (event_id, step_no) attributes the step's cost to its tool calls without copying it.
    joined = conn.execute(
        """
        SELECT a.idem_key, c.input_tokens FROM action_log a
          JOIN llm_calls c ON c.event_id = a.event_id AND c.step_no = a.step_no
         ORDER BY a.id
        """
    ).fetchall()
    assert [r["input_tokens"] for r in joined] == [100, 100]


def test_failed_turn_still_records_its_model_calls(conn, sandbox, tmp_path):
    class RaisesOnThirdCall(FakeLLM):
        def complete(self, system, messages, tools):
            if len(self.calls) == 2:
                raise ConnectionError("connection reset")
            return super().complete(system, messages, tools)

    event_id = db.enqueue(conn, "t1", "will fail")
    llm = RaisesOnThirdCall(
        [
            make_response(bash_call("toolu_1", "true"), stop_reason="tool_use", input_tokens=40),
            make_response(bash_call("toolu_2", "true"), stop_reason="tool_use", input_tokens=60),
        ]
    )
    process_one(conn, sandbox, llm, runs_dir=tmp_path)

    assert event_row(conn, event_id)["status"] == "pending"
    assert db.conversation_messages(conn, "t1") == []
    calls = db.conversation_llm_calls(conn, "t1")
    assert [(c["event_id"], c["step_no"], c["input_tokens"]) for c in calls] == [
        (event_id, 1, 40),
        (event_id, 2, 60),
        (event_id, 3, None),
    ]
    assert calls[-1]["reserved"] and calls[-1]["cost_usd"] > 0
    assert db.conversation_token_totals(conn, "t1")["input_tokens"] == 100


def test_action_log_has_no_token_columns(conn):
    columns = {
        r["column_name"]
        for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'action_log'"
        ).fetchall()
    }
    assert columns.isdisjoint(set(db.TOKEN_FIELDS) | {"latency_ms"})
    assert {"event_id", "step_no", "exec_ms", "wall_ms"} <= columns


# Sandbox lifecycle in the worker (no Docker needed)
class LifecycleSandbox(LocalSandbox):
    def __init__(self, root, fail_wake: bool = False) -> None:
        super().__init__(root, require_approval=False)
        self.fail_wake = fail_wake
        self.calls: list[str] = []

    def ensure_running(self):
        from agent.sandbox import WakeResult

        self.calls.append("wake")
        if self.fail_wake:
            raise DockerError("docker daemon gone")
        return WakeResult(wake_ms=42, kind="started")

    def hibernate(self, mode=None) -> None:
        self.calls.append(f"hibernate:{mode}")


def test_worker_uses_one_sandbox_per_conversation_and_hibernates(conn, tmp_path):
    made: dict[str, LifecycleSandbox] = {}

    def factory(conversation_id: str) -> LifecycleSandbox:
        made[conversation_id] = LifecycleSandbox(tmp_path / conversation_id)
        return made[conversation_id]

    event_id = db.enqueue(conn, "t1", "hi")
    process_one(conn, factory, FakeLLM([text_response("hello")]), runs_dir=tmp_path, hibernate_mode="pause")

    assert list(made) == ["t1"]
    assert made["t1"].calls == ["wake", "hibernate:pause"]
    row = event_row(conn, event_id)
    assert (row["status"], row["sandbox_wake_ms"], row["sandbox_wake_kind"]) == ("done", 42, "started")


def test_worker_hibernates_after_failed_turn(conn, tmp_path):
    sandbox = LifecycleSandbox(tmp_path / "ws")
    event_id = db.enqueue(conn, "t1", "hi")

    process_one(conn, lambda _conversation: sandbox, FailingLLM(), runs_dir=tmp_path)

    assert sandbox.calls == ["wake", "hibernate:None"]
    assert event_row(conn, event_id)["status"] == "pending"


def test_failed_wake_releases_event(conn, tmp_path):
    sandbox = LifecycleSandbox(tmp_path / "ws", fail_wake=True)
    event_id = db.enqueue(conn, "t1", "hi")

    process_one(conn, lambda _conversation: sandbox, FakeLLM([]), runs_dir=tmp_path)

    row = event_row(conn, event_id)
    assert (row["status"], row["error"]) == ("pending", "DockerError: docker daemon gone")
    assert sandbox.calls == ["wake", "hibernate:None"]


def test_claim_records_claimed_at(conn):
    event_id = db.enqueue(conn, "t1", "hi")
    assert event_row(conn, event_id)["claimed_at"] is None
    db.claim_event(conn)
    row = event_row(conn, event_id)
    assert row["claimed_at"] is not None
    assert row["claimed_at"] >= row["created_at"]


# Retry after a failure mid-turn
def test_failed_turn_leaves_no_messages_and_retry_is_clean(conn, sandbox, tmp_path):
    class RaisesOnSecondCall(FakeLLM):
        def complete(self, system, messages, tools):
            if self.calls:
                self.calls.append(messages)
                raise ConnectionError("connection reset")
            return super().complete(system, messages, tools)

    event_id = db.enqueue(conn, "t1", "make a file")
    llm = RaisesOnSecondCall([make_response(bash_call("toolu_a1", "echo first"), stop_reason="tool_use")])
    process_one(conn, sandbox, llm, runs_dir=tmp_path)

    row = event_row(conn, event_id)
    assert (row["status"], row["attempts"]) == ("pending", 1)
    assert row["error"] == "ConnectionError: connection reset"
    assert db.conversation_messages(conn, "t1") == []
    # The audit trail of the failed attempt survives.
    assert [(a["idem_key"], a["status"]) for a in db.conversation_actions(conn, "t1")] == [(f"{event_id}:1:toolu_a1", "done")]

    retry = FakeLLM(
        [make_response(bash_call("toolu_b1", "echo second"), stop_reason="tool_use"), text_response("made it")]
    )
    process_one(conn, sandbox, retry, runs_dir=tmp_path)

    assert retry.calls[0] == [{"role": "user", "content": "make a file"}]
    row = event_row(conn, event_id)
    assert (row["status"], row["attempts"], row["error"]) == ("done", 2, None)
    messages = db.conversation_messages(conn, "t1")
    assert [(m["seq"], m["role"], m["event_id"]) for m in messages] == [
        (0, "user", event_id),
        (1, "assistant", event_id),
        (2, "user", event_id),
        (3, "assistant", event_id),
    ]
    assert messages[1]["content"][0]["id"] == "toolu_b1"
    assert messages[2]["content"][0]["tool_use_id"] == "toolu_b1"
    assert "second" in messages[2]["content"][0]["content"]
    assert [a["idem_key"] for a in db.conversation_actions(conn, "t1")] == [
        f"{event_id}:1:toolu_a1",
        f"{event_id}:1:toolu_b1",
    ]


def test_worker_that_lost_its_lease_writes_nothing(conn, tmp_path):
    event_id = db.enqueue(conn, "t1", "slow task")

    class StealingSandbox(LocalSandbox):
        def exec(self, cmd: str, timeout_s: int = 60) -> ExecResult:
            # Another worker takes over after our lease "expired".
            with db.connect(config.TEST_DATABASE_URL) as other:
                other.execute("UPDATE events SET attempts = attempts + 1 WHERE id = %s", (event_id,))
            return super().exec(cmd, timeout_s)

    llm = FakeLLM([make_response(bash_call("toolu_1", "true"), stop_reason="tool_use"), text_response("done")])
    process_one(conn, StealingSandbox(tmp_path / "ws", require_approval=False), llm, runs_dir=tmp_path)

    row = event_row(conn, event_id)
    assert (row["status"], row["attempts"]) == ("running", 2)  # untouched: the new owner holds it
    assert db.conversation_messages(conn, "t1") == []
    assert len(llm.calls) == 1  # the lease check before the next model call stopped the turn


def test_cli_enqueue_worker_once_and_show(conn, tmp_path, monkeypatch, capsys):
    from agent import cli

    monkeypatch.setattr(config, "DATABASE_URL", config.TEST_DATABASE_URL)
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "not-used")
    monkeypatch.setattr(cli, "AnthropicLLM", lambda: FakeLLM([text_response("pong")]))
    monkeypatch.setattr("agent.loop.DEFAULT_RUNS_DIR", tmp_path)

    assert cli.main(["enqueue", "--conversation", "cli-conversation", "ping"]) == 0
    monkeypatch.setattr("sys.stdin", _Terminal())  # the local sandbox asks for approval at a terminal
    assert cli.main(["worker", "--once", "--sandbox", "local"]) == 0
    assert cli.main(["worker", "--once", "--sandbox", "local"]) == 0
    assert cli.main(["show", "--conversation", "cli-conversation"]) == 0

    out = capsys.readouterr().out
    assert "enqueued event 1 on conversation cli-conversation" in out
    assert "no event to process" in out
    assert "event 1: done, attempts=1" in out
    assert "[0] user (event 1): ping" in out
    assert "[1] assistant (event 1): pong" in out
    assert "=== Model calls (1) ===" in out
    assert "step 1 fake-model stop=end_turn" in out
    assert "event total: in=10 out=5 cache_write=0 cache_read=0" in out
    assert "conversation total: in=10 out=5 cache_write=0 cache_read=0" in out
    assert "enqueue->claim: " in out and "sandbox wake: n/a" in out

# Transient vs permanent errors
REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def status_error(cls, status: int, body: Any = None):
    return cls(f"Error code: {status}", response=httpx2.Response(status, request=REQUEST), body=body)


class RaisingLLM:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    def complete(self, system, messages, tools):
        raise self.exc


@pytest.mark.parametrize("exc", [
    anthropic.APITimeoutError(request=REQUEST),
    anthropic.APIConnectionError(request=REQUEST),
    status_error(anthropic.RateLimitError, 429),
    status_error(anthropic.InternalServerError, 500),
    status_error(anthropic.OverloadedError, 529),
    # An overloaded error sent mid-stream arrives with the stream's 200 status.
    status_error(anthropic.APIStatusError, 200, {"type": "error", "error": {"type": "overloaded_error"}}),
    TimeoutError("timed out"),
    ConnectionError("connection reset"),
    DockerError("docker daemon gone"),
], ids=lambda e: type(e).__name__)
def test_transient_error_is_retried(conn, sandbox, tmp_path, exc):
    event_id = db.enqueue(conn, "t1", "hello")
    process_one(conn, sandbox, RaisingLLM(exc), runs_dir=tmp_path)

    row = event_row(conn, event_id)
    assert (row["status"], row["attempts"], row["finished_at"]) == ("pending", 1, None)
    assert row["error"].startswith(type(exc).__name__)

    process_one(conn, sandbox, FakeLLM([text_response("ok")]), runs_dir=tmp_path)
    assert (event_row(conn, event_id)["status"], event_row(conn, event_id)["attempts"]) == ("done", 2)


@pytest.mark.parametrize("exc", [
    status_error(anthropic.BadRequestError, 400, {"type": "error", "error": {
        "type": "invalid_request_error", "message": "Invalid signature in thinking block"}}),
    status_error(anthropic.AuthenticationError, 401),
    status_error(anthropic.NotFoundError, 404),
    KeyError("content"),
], ids=lambda e: type(e).__name__)
def test_permanent_error_fails_on_first_attempt(conn, sandbox, tmp_path, exc):
    event_id = db.enqueue(conn, "t1", "hello")
    process_one(conn, sandbox, RaisingLLM(exc), runs_dir=tmp_path)

    row = event_row(conn, event_id)
    assert (row["status"], row["attempts"], row["stop_reason"]) == ("failed", 1, "error")
    assert row["finished_at"] is not None
    assert row["error"] == f"{type(exc).__name__}: {exc}"
    assert db.conversation_messages(conn, "t1") == []
    assert process_one(conn, sandbox, FakeLLM([text_response("unused")]), runs_dir=tmp_path) is None


class _Terminal:
    def isatty(self) -> bool:
        return True


@pytest.fixture
def cli_worker(conn, tmp_path, monkeypatch):
    from agent import cli

    monkeypatch.setattr(config, "DATABASE_URL", config.TEST_DATABASE_URL)
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "not-used")
    monkeypatch.setattr(cli, "AnthropicLLM", lambda: FakeLLM([text_response("pong")]))
    monkeypatch.setattr("agent.loop.DEFAULT_RUNS_DIR", tmp_path)
    assert cli.main(["enqueue", "--conversation", "cli-conversation", "ping"]) == 0
    return cli


def test_worker_refuses_an_unapproved_local_shell(cli_worker, conn, monkeypatch, capsys):
    """Its turns read web pages; an unconfined, unapproved shell would let a page run anything as the owner."""
    monkeypatch.setattr("sys.stdin", _Terminal())
    assert cli_worker.main(["worker", "--once", "--sandbox", "local", "--no-approval"]) == 2
    assert "refused" in capsys.readouterr().err
    assert event_row(conn, 1)["status"] == "pending"


def test_worker_refuses_local_approval_without_a_terminal(cli_worker, conn, capsys):
    """Under launchd or a pipe every approval prompt would be denied, which pushes towards --no-approval."""
    assert not __import__("sys").stdin.isatty()  # pytest's captured stdin, like a daemon's
    assert cli_worker.main(["worker", "--once", "--sandbox", "local"]) == 2
    assert "stdin is not one" in capsys.readouterr().err
    assert event_row(conn, 1)["status"] == "pending"
