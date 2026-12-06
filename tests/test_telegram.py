"""Telegram channel: linking, unlinked chats ignored, enqueue, replies sent once. FakeTelegram + FakeLLM only."""

import pytest
from anthropic.types import TextBlock

from agent import config, db, telegram
from agent.sandbox import LocalSandbox
from agent.worker import process_one
from aoa_helpers import FakeTelegram, link_chat, message_update, reset
from test_loop import FakeLLM, make_response

ALICE = "alice@example.com"
CHAT = 424242


@pytest.fixture
def conn():
    with db.connect(config.TEST_DATABASE_URL) as c:
        reset(c)
        yield c


@pytest.fixture
def api():
    return FakeTelegram()


def events(conn):
    return conn.execute("SELECT * FROM events ORDER BY id").fetchall()


def outbox(conn):
    return conn.execute("SELECT * FROM telegram_outbox ORDER BY id").fetchall()


def test_link_code_links_one_private_chat_once(conn, api):
    code = telegram.create_link_code(conn, ALICE)
    api.updates = [message_update(1, CHAT, f"/start {code}"), message_update(2, 777, code)]
    assert telegram.poll_once(conn, api) == 2

    (chat,) = conn.execute("SELECT * FROM telegram_chats").fetchall()
    assert (chat["chat_id"], chat["owner_email"]) == (CHAT, ALICE)
    conv = conn.execute("SELECT * FROM conversations WHERE id = %s", (chat["conversation_id"],)).fetchone()
    assert conv["owner_email"] == ALICE
    # The code is single-use: the second chat stays unlinked and gets no reply.
    telegram.deliver_pending(conn, api)
    assert [m["chat_id"] for m in api.sent] == [CHAT]
    assert ALICE in api.sent[0]["text"]
    # The code itself is not stored.
    assert code not in str(conn.execute("SELECT * FROM telegram_link_codes").fetchall())


def test_expired_or_wrong_code_does_not_link(conn, api):
    code = telegram.create_link_code(conn, ALICE)
    conn.execute("UPDATE telegram_link_codes SET expires_at = now() - interval '1 second'")
    api.updates = [message_update(1, CHAT, code), message_update(2, CHAT, "ABCDEFGH")]
    telegram.poll_once(conn, api)
    assert conn.execute("SELECT count(*) AS n FROM telegram_chats").fetchone()["n"] == 0
    assert outbox(conn) == []


def test_unlinked_and_group_chats_are_ignored(conn, api):
    link_chat(conn, CHAT, ALICE)
    api.updates = [
        message_update(1, 555, "hello, run rm -rf /"),         # unlinked private chat
        message_update(2, -100123, "hi", chat_type="group"),   # group chat
        message_update(3, CHAT, "hi", chat_type="supergroup"),  # linked id, but not a private chat
        {"update_id": 4, "edited_message": {"chat": {"id": CHAT, "type": "private"}, "text": "x"}},
    ]
    assert telegram.poll_once(conn, api) == 4
    assert events(conn) == []
    assert outbox(conn) == []
    assert api.sent == []
    # The offset moved past all of them, so they are not handled again.
    assert conn.execute("SELECT update_offset FROM telegram_state").fetchone()["update_offset"] == 5


def test_linked_message_runs_a_turn_and_the_answer_is_sent_once(conn, api, tmp_path):
    conversation_id = link_chat(conn, CHAT, ALICE)
    api.updates = [message_update(10, CHAT, "what is 2+2?")]
    telegram.poll_once(conn, api)
    telegram.poll_once(conn, api)  # same updates again: the stored offset skips them
    (event,) = events(conn)
    assert (event["conversation_id"], event["source"], event["reply_chat_id"]) == (conversation_id, "telegram", CHAT)

    llm = FakeLLM([make_response(TextBlock(type="text", text="4"), stop_reason="end_turn")])
    process_one(conn, LocalSandbox(tmp_path / "ws", require_approval=False), llm, runs_dir=tmp_path,
                telegram_api=api)
    assert api.texts(CHAT) == ["4"]
    telegram.deliver_pending(conn, api)
    assert api.texts(CHAT) == ["4"]
    (row,) = outbox(conn)
    assert (row["kind"], row["status"], row["event_id"]) == ("answer", "sent", event["id"])


def test_answer_survives_a_telegram_outage(conn, api, tmp_path):
    link_chat(conn, CHAT, ALICE)
    db.enqueue(conn, "tg-test-%s" % CHAT, "hi", source="telegram", reply_chat_id=CHAT)
    api.fail_with = telegram.TelegramError("sendMessage: URLError: offline")
    llm = FakeLLM([make_response(TextBlock(type="text", text="hello"), stop_reason="end_turn")])
    process_one(conn, LocalSandbox(tmp_path / "ws", require_approval=False), llm, runs_dir=tmp_path,
                telegram_api=api)
    assert outbox(conn)[0]["status"] == "pending"
    api.fail_with = None
    telegram.deliver_pending(conn, api)
    assert api.sent == []  # waits before retrying
    conn.execute("UPDATE telegram_outbox SET claimed_at = now() - interval '1 minute'")
    telegram.deliver_pending(conn, api)
    assert api.texts(CHAT) == ["hello"]


def test_interrupted_send_is_not_repeated(conn, api):
    link_chat(conn, CHAT, ALICE)
    telegram.queue_message(conn, CHAT, "once", kind="info", owner_email=ALICE)
    # A sender that crashed after claiming the row leaves it in 'sending'.
    conn.execute("UPDATE telegram_outbox SET status = 'sending', claimed_at = now() - interval '1 hour'")
    telegram.deliver_pending(conn, api)
    assert api.sent == []
    assert outbox(conn)[0]["status"] == "unknown"


def test_permanent_send_error_stops_at_once(conn, api):
    link_chat(conn, CHAT, ALICE)
    telegram.queue_message(conn, CHAT, "hi", kind="info", owner_email=ALICE)
    api.fail_with = telegram.TelegramError("sendMessage: HTTP 403 Forbidden: bot was blocked by the user",
                                           permanent=True)
    assert telegram.deliver_pending(conn, api) == 0
    (row,) = outbox(conn)
    assert (row["status"], row["attempts"]) == ("failed", 1)
    assert row["error"] == "not retried (permanent): sendMessage: HTTP 403 Forbidden: bot was blocked by the user"

    api.fail_with = None
    conn.execute("UPDATE telegram_outbox SET claimed_at = now() - interval '1 hour'")
    telegram.deliver_pending(conn, api)
    assert api.sent == [] and outbox(conn)[0]["attempts"] == 1


def test_transient_send_error_is_retried(conn, api):
    link_chat(conn, CHAT, ALICE)
    telegram.queue_message(conn, CHAT, "hi", kind="info", owner_email=ALICE)
    api.fail_with = telegram.TelegramError("sendMessage: HTTP 429 Too Many Requests: retry after 5")
    telegram.deliver_pending(conn, api)
    assert (outbox(conn)[0]["status"], outbox(conn)[0]["attempts"]) == ("pending", 1)

    api.fail_with = None
    conn.execute("UPDATE telegram_outbox SET claimed_at = now() - interval '1 hour'")
    assert telegram.deliver_pending(conn, api) == 1
    assert api.texts(CHAT) == ["hi"] and outbox(conn)[0]["status"] == "sent"


def test_messages_over_budget_are_answered_without_a_turn(conn, api, monkeypatch):
    link_chat(conn, CHAT, ALICE)
    monkeypatch.setattr(config, "USER_DAILY_BUDGET_USD", 0.0)
    api.updates = [message_update(1, CHAT, "hi")]
    telegram.poll_once(conn, api)
    telegram.deliver_pending(conn, api)
    assert events(conn) == []
    assert "daily budget" in api.texts(CHAT)[0]

def test_wrong_code_guesses_are_capped_per_chat(conn, api):
    for i in range(telegram.LINK_GUESSES_PER_HOUR):
        api.updates.append(message_update(i + 1, CHAT, "ABCDEFGH"))
    telegram.poll_once(conn, api)
    # The sixth try is not checked at all, even with the right code, and the code stays usable.
    code = telegram.create_link_code(conn, ALICE)
    api.updates = [message_update(10, CHAT, code)]
    telegram.poll_once(conn, api)
    assert conn.execute("SELECT count(*) AS n FROM telegram_chats").fetchone()["n"] == 0
    assert conn.execute("SELECT used_at FROM telegram_link_codes").fetchone()["used_at"] is None
    assert outbox(conn) == []
    # The cap is per chat: another chat can still use the code.
    api.updates = [message_update(11, 777, code)]
    telegram.poll_once(conn, api)
    assert conn.execute("SELECT chat_id FROM telegram_chats").fetchone()["chat_id"] == 777
    # Plain text from an unlinked chat is not a guess and does not count.
    api.updates = [message_update(12, 888, "hello there")]
    telegram.poll_once(conn, api)
    assert conn.execute("SELECT count(*) AS n FROM telegram_link_failures WHERE chat_id = 888").fetchone()["n"] == 0


def test_capped_chat_can_try_again_after_an_hour(conn, api):
    for i in range(telegram.LINK_GUESSES_PER_HOUR):
        api.updates.append(message_update(i + 1, CHAT, "ABCDEFGH"))
    telegram.poll_once(conn, api)
    conn.execute("UPDATE telegram_link_failures SET created_at = now() - interval '61 minutes'")
    code = telegram.create_link_code(conn, ALICE)
    api.updates = [message_update(20, CHAT, code)]
    telegram.poll_once(conn, api)
    assert conn.execute("SELECT chat_id FROM telegram_chats").fetchone()["chat_id"] == CHAT
