"""Shared doubles for the always-on tests: a fake Telegram Bot API and database setup."""

from typing import Any

from agent import db
from agent.telegram import TelegramError

ALL_TABLES = (
    "llm_calls, action_log, messages, events, conversations, telegram_link_codes, telegram_chats, "
    "telegram_state, telegram_outbox, schedules, schedule_runs, budget_notices, schedule_requests, "
    "telegram_link_failures"
)


def reset(conn) -> None:
    db.apply_schema(conn)
    conn.execute(f"TRUNCATE {ALL_TABLES} RESTART IDENTITY CASCADE")


class FakeTelegram:
    """Stands in for TelegramClient. Records sendMessage calls; serves scripted updates."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []
        self.fail_with: BaseException | None = None
        self.calls: list[dict[str, Any]] = []  # button answers and edits
        # Errors raised after a sendMessage was delivered (the reply was lost), one per send.
        self.deliver_then_fail: list[BaseException] = []

    def call(self, method: str, params: dict[str, Any], timeout_s: float = 15) -> Any:
        if method == "sendMessage":
            if self.fail_with is not None:
                raise self.fail_with
            self.sent.append(params)
            if self.deliver_then_fail:
                raise self.deliver_then_fail.pop(0)
            return {"message_id": len(self.sent)}
        if method == "getUpdates":
            return [u for u in self.updates if u["update_id"] >= params["offset"]]
        if method in ("answerCallbackQuery", "editMessageReplyMarkup"):
            self.calls.append({"method": method, **params})
            return True
        if method == "getMe":
            return {"username": "test_bot"}
        raise TelegramError(f"unexpected method {method}")

    def texts(self, chat_id: int | None = None) -> list[str]:
        return [m["text"] for m in self.sent if chat_id is None or m["chat_id"] == chat_id]


def message_update(update_id: int, chat_id: int, text: str | None, chat_type: str = "private") -> dict[str, Any]:
    message: dict[str, Any] = {"message_id": update_id, "chat": {"id": chat_id, "type": chat_type},
                               "from": {"id": chat_id}, "date": 0}
    if text is not None:
        message["text"] = text
    return {"update_id": update_id, "message": message}


def callback_update(update_id: int, chat_id: int, data: str, chat_type: str = "private") -> dict[str, Any]:
    """A button press on a message the bot sent to chat_id."""
    message = {"message_id": 900 + update_id, "chat": {"id": chat_id, "type": chat_type}, "date": 0}
    return {"update_id": update_id,
            "callback_query": {"id": f"cq{update_id}", "from": {"id": chat_id}, "message": message, "data": data}}


def add_conversation(conn, conversation_id: str, owner: str, title: str = "t") -> str:
    conn.execute("INSERT INTO conversations (id, owner_email, title) VALUES (%s, %s, %s)",
                 (conversation_id, owner, title))
    return conversation_id


def link_chat(conn, chat_id: int, owner: str) -> str:
    """Link a chat directly (the code flow has its own test). Returns its conversation id."""
    conversation_id = add_conversation(conn, f"tg-test-{chat_id}", owner, "Telegram")
    conn.execute("INSERT INTO telegram_chats (chat_id, owner_email, conversation_id) VALUES (%s, %s, %s)",
                 (chat_id, owner, conversation_id))
    return conversation_id
