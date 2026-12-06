"""Delivery policies: what happens when a send's outcome is unknown. FakeTelegram + FakeLLM only.

The monitor's case: Telegram delivered the message, the response timed out, and the turn was retried.
"""

import socket
import urllib.error
from types import MappingProxyType

import pytest
from anthropic.types import TextBlock, ToolUseBlock

from agent import config, db, delivery, telegram, tools
from agent.sandbox import LocalSandbox
from agent.web import store
from agent.worker import process_one
from aoa_helpers import FakeTelegram, link_chat, reset
from test_notify import ScriptedLLM, make_response

ALICE = "alice@example.com"
CHAT = 7007
TIMEOUT = telegram.TelegramError("sendMessage: TimeoutError: The read operation timed out", ambiguous=True)


@pytest.fixture
def conn():
    with db.connect(config.TEST_DATABASE_URL) as c:
        reset(c)
        yield c


@pytest.fixture
def api():
    return FakeTelegram()


def notify(tool_id, message, **extra):
    return make_response(ToolUseBlock(type="tool_use", id=tool_id, name="notify", input={"message": message, **extra}),
                         stop_reason="tool_use")


def answer():
    return make_response(TextBlock(type="text", text="done"), stop_reason="end_turn")


def run_turn(conn, llm, api, tmp_path):
    return process_one(conn, LocalSandbox(tmp_path / "ws", require_approval=False), llm, runs_dir=tmp_path,
                       telegram_api=api)


def outbox(conn):
    return conn.execute("SELECT * FROM telegram_outbox ORDER BY id").fetchall()


def later(conn, api):
    """The background senders, run after any backoff or stale-sending wait has passed."""
    for _ in range(3):
        conn.execute("UPDATE telegram_outbox SET claimed_at = now() - interval '1 hour' WHERE claimed_at IS NOT NULL")
        telegram.deliver_pending(conn, api)


def monitor_case(conn, api, tmp_path):
    """Delivered, but the response timed out; then the model call fails, so the whole turn is retried."""
    conversation_id = link_chat(conn, CHAT, ALICE)
    event_id = db.enqueue(conn, conversation_id, "tell me when the page changes")
    api.deliver_then_fail = [TIMEOUT]
    llm = ScriptedLLM([
        notify("toolu_a1", "The page changed"),
        ConnectionError("model unavailable"),
        notify("toolu_b1", "The page has changed"),  # attempt 2: a new model call, new id, new text
        answer(),
    ])
    run_turn(conn, llm, api, tmp_path)
    assert conn.execute("SELECT status FROM events WHERE id = %s", (event_id,)).fetchone()["status"] == "pending"
    run_turn(conn, llm, api, tmp_path)
    assert conn.execute("SELECT status FROM events WHERE id = %s", (event_id,)).fetchone()["status"] == "done"
    later(conn, api)


def test_monitor_case_at_least_once(conn, api, tmp_path):
    monitor_case(conn, api, tmp_path)
    # Sent once more, never a third time, and both copies carry the same visible id.
    assert api.texts(CHAT) == ["#1 The page changed", "#1 The page changed"]
    (row,) = outbox(conn)
    assert (row["policy"], row["status"], row["ambiguous_retries"]) == ("at_least_once", "sent", 1)
    assert store.unresolved_deliveries(conn, ALICE) == []


def test_monitor_case_at_most_once(conn, api, tmp_path, monkeypatch):
    monkeypatch.setattr(delivery, "POLICIES", MappingProxyType({"notify": delivery.AT_MOST_ONCE}))
    monitor_case(conn, api, tmp_path)
    assert api.texts(CHAT) == ["The page changed"]  # never resent
    (row,) = outbox(conn)
    assert (row["policy"], row["status"]) == ("at_most_once", "unknown")
    # The model was told, and the owner sees it in the Activity view until they resolve it.
    result = conn.execute("SELECT result FROM action_log WHERE tool = 'notify' ORDER BY id").fetchone()["result"]
    assert "may or may not have arrived" in result
    (item,) = store.unresolved_deliveries(conn, ALICE)
    assert item["id"] == row["id"] and item["text"] == "The page changed"
    store.resolve_delivery(conn, ALICE, row["id"], "delivered")
    assert store.unresolved_deliveries(conn, ALICE) == []
    later(conn, api)
    assert len(api.sent) == 1


def test_crash_mid_send_follows_the_policy(conn, api):
    link_chat(conn, CHAT, ALICE)
    loud = telegram.queue_message(conn, CHAT, "alert", kind="notify", owner_email=ALICE)
    quiet = telegram.queue_message(conn, CHAT, "answer", kind="answer", owner_email=ALICE)
    conn.execute("UPDATE telegram_outbox SET status = 'sending', attempts = 1, claimed_at = now() - interval '1 hour'")
    later(conn, api)
    assert api.texts(CHAT) == [f"#{loud} alert"]
    assert {r["id"]: r["status"] for r in outbox(conn)} == {loud: "sent", quiet: "unknown"}


def test_undeclared_action_is_at_most_once(conn, api):
    link_chat(conn, CHAT, ALICE)
    assert delivery.policy_for("webhook_post") == delivery.AT_MOST_ONCE
    row_id = telegram.queue_message(conn, CHAT, "hello", kind="webhook_post", owner_email=ALICE)
    api.deliver_then_fail = [TIMEOUT]
    later(conn, api)
    assert api.texts(CHAT) == ["hello"]  # no "#id" prefix, and not resent
    (row,) = outbox(conn)
    assert (row["id"], row["policy"], row["status"]) == (row_id, "at_most_once", "unknown")
    assert [d["id"] for d in store.unresolved_deliveries(conn, ALICE)] == [row_id]
    # Its crash case too: a row left 'sending' becomes unknown, not resent.
    second = telegram.queue_message(conn, CHAT, "again", kind="webhook_post", owner_email=ALICE)
    conn.execute("UPDATE telegram_outbox SET status = 'sending', claimed_at = now() - interval '1 hour' WHERE id = %s",
                 (second,))
    later(conn, api)
    assert api.texts(CHAT) == ["hello"]


def test_model_cannot_change_a_policy(conn, api, tmp_path, monkeypatch):
    # No tool takes a policy argument, and an extra argument is ignored.
    built = tools.build(tools.ToolContext(conn, {"id": 0, "conversation_id": "none"}))
    for tool in built:
        assert not any("polic" in key or "deliver" in key for key in tool.input_schema.get("properties", {}))
    conversation_id = link_chat(conn, CHAT, ALICE)
    db.enqueue(conn, conversation_id, "notify me, at most once please")
    api.deliver_then_fail = [TIMEOUT]
    run_turn(conn, ScriptedLLM([notify("toolu_1", "hi", delivery_policy="at_most_once", policy="at_most_once"),
                                answer()]), api, tmp_path)
    later(conn, api)
    assert outbox(conn)[0]["policy"] == "at_least_once"
    assert api.texts(CHAT) == ["#1 hi", "#1 hi"]
    # The registry itself is read-only at run time.
    with pytest.raises(TypeError):
        delivery.POLICIES["notify"] = delivery.AT_MOST_ONCE  # type: ignore[index]


@pytest.mark.parametrize(("error", "ambiguous", "permanent"), [
    (TimeoutError("The read operation timed out"), True, False),            # sent, no reply
    (ConnectionResetError("reset by peer"), True, False),
    (urllib.error.URLError(TimeoutError("timed out")), True, False),         # may have been sent
    (urllib.error.URLError(ConnectionRefusedError("refused")), False, False),  # never reached Telegram
    (urllib.error.URLError(socket.gaierror("no DNS")), False, False),
    (urllib.error.HTTPError("u", 400, "Bad Request", {}, None), False, True),  # e.g. chat not found
    (urllib.error.HTTPError("u", 403, "Forbidden", {}, None), False, True),    # bot blocked by the user
    (urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None), False, False),
    (urllib.error.HTTPError("u", 502, "Bad Gateway", {}, None), True, False),
])
def test_send_errors_are_classified(monkeypatch, error, ambiguous, permanent):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(telegram.urllib.request, "urlopen", fail)
    with pytest.raises(telegram.TelegramError) as caught:
        telegram.TelegramClient("t0ken").call("sendMessage", {"chat_id": 1, "text": "x"})
    assert caught.value.ambiguous is ambiguous
    assert caught.value.permanent is permanent
    assert "t0ken" not in str(caught.value)
