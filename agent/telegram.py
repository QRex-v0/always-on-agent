"""Telegram channel: long polling (getUpdates), chat linking, and the outbox of messages to send.

- `agent telegram link` stores the sha256 of a one-time code. Sending the code to the bot
  from a private chat links that chat to the user and gives it a dedicated conversation.
- Only linked private chats are served. Every other update is dropped without a reply. An unlinked
  chat that sends LINK_GUESSES_PER_HOUR wrong codes in an hour is not checked again until the hour passes.
- Buttons on approval messages arrive as callback queries (agent.approvals).
- A message from a linked chat enqueues an event (source='telegram', reply_chat_id=chat).
  The worker writes the final answer to telegram_outbox in the transaction that completes
  the turn. What happens when a send's outcome is unknown depends on the row's delivery policy
  (agent.delivery): at_most_once rows become 'unknown', at_least_once rows are sent once more.
"""

import hashlib
import json
import logging
import secrets
import socket
import ssl
import threading
import urllib.error
import urllib.request
from typing import Any, Protocol

import psycopg
from psycopg.types.json import Jsonb

from agent import budget, config, db, delivery
from agent.fetch import tls_context

log = logging.getLogger(__name__)

API_BASE = "https://api.telegram.org"
POLL_TIMEOUT_S = 25
CODE_TTL_MIN = 10
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 8
LINK_GUESSES_PER_HOUR = 5  # wrong codes per unlinked chat; then its messages are ignored until the hour passes
MAX_TEXT = 4000  # Telegram's limit is 4096 characters per message, minus room for the "#<id> " prefix
SEND_ATTEMPTS = 10
RETRY_STEP_S = 30  # wait 30 s after the first failed send, 60 s after the second, ...
STALE_SENDING_S = 120
# Only one poller per database: Telegram allows one getUpdates caller per bot.
_POLLER_LOCK = 0x616F6103


class TelegramError(RuntimeError):
    """ambiguous: the request may have reached Telegram (timeout, reset, HTTP 5xx, unreadable reply),
    so a sendMessage may have been delivered. False: Telegram certainly did not act on it.

    permanent: Telegram refused the request in a way that sending it again cannot fix (HTTP 4xx other
    than 429, such as 400 chat not found or 403 bot blocked by the user)."""

    def __init__(self, message: str, *, ambiguous: bool = False, permanent: bool = False) -> None:
        super().__init__(message)
        self.ambiguous = ambiguous
        self.permanent = permanent


def _is_permanent_status(code: Any) -> bool:
    return isinstance(code, int) and 400 <= code < 500 and code != 429


class TelegramAPI(Protocol):
    def call(self, method: str, params: dict[str, Any], timeout_s: float = 15) -> Any: ...


class TelegramClient:
    """Bot API over HTTPS. The token is part of every URL, so URLs are never logged or raised."""

    def __init__(self, token: str | None = None) -> None:
        self._token = token or config.TELEGRAM_BOT_TOKEN
        if not self._token:
            raise TelegramError("TELEGRAM_BOT_TOKEN is not set")

    def call(self, method: str, params: dict[str, Any], timeout_s: float = 15) -> Any:
        request = urllib.request.Request(
            f"{API_BASE}/bot{self._token}/{method}",
            data=json.dumps(params).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_s, context=tls_context()) as resp:
                body = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read()).get("description", "")
            except (ValueError, OSError):
                detail = ""
            raise TelegramError(f"{method}: HTTP {exc.code} {detail}".strip(), ambiguous=exc.code >= 500,
                                permanent=_is_permanent_status(exc.code)) from None
        except urllib.error.URLError as exc:
            # Raised while connecting or sending. Refused, unresolvable and TLS failures never reached the API.
            sure = isinstance(exc.reason, (ConnectionRefusedError, socket.gaierror, ssl.SSLError))
            raise TelegramError(f"{method}: URLError: {exc.reason}", ambiguous=not sure) from None
        except (OSError, ValueError) as exc:
            # Raised while waiting for or reading the reply: the request was sent.
            raise TelegramError(f"{method}: {type(exc).__name__}: {exc}", ambiguous=True) from None
        if not body.get("ok"):
            raise TelegramError(f"{method}: {body.get('description', 'not ok')}",
                                permanent=_is_permanent_status(body.get("error_code")))
        return body["result"]


def _hash(code: str) -> str:
    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


def create_link_code(conn: psycopg.Connection, owner_email: str) -> str:
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
    conn.execute(
        """INSERT INTO telegram_link_codes (code_hash, owner_email, expires_at)
           VALUES (%s, %s, now() + make_interval(mins => %s))""",
        (_hash(code), owner_email.strip().lower(), CODE_TTL_MIN),
    )
    return code


def owner_chat(conn: psycopg.Connection, owner_email: str) -> int | None:
    """The chat that notifications for this user go to: the most recently linked one."""
    row = conn.execute(
        "SELECT chat_id FROM telegram_chats WHERE owner_email = %s ORDER BY linked_at DESC LIMIT 1",
        (owner_email,),
    ).fetchone()
    return row["chat_id"] if row else None


def queue_message(
    conn: psycopg.Connection,
    chat_id: int,
    text: str,
    *,
    kind: str,
    owner_email: str | None = None,
    event_id: int | None = None,
    idem_key: str | None = None,
    reply_markup: dict[str, Any] | None = None,
) -> int | None:
    """Add a message to the outbox. Returns its id, or None if idem_key was already queued."""
    row = conn.execute(
        """INSERT INTO telegram_outbox (chat_id, owner_email, kind, text, event_id, idem_key, reply_markup, policy)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (idem_key) DO NOTHING RETURNING id""",
        (chat_id, owner_email, kind, _clip(text), event_id, idem_key,
         Jsonb(reply_markup) if reply_markup is not None else None, delivery.policy_for(kind)),
    ).fetchone()
    return row["id"] if row else None


def _clip(text: str) -> str:
    text = text.strip() or "(empty answer)"
    return text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 20].rstrip() + "\n\n[... truncated]"


def send_now(api: TelegramAPI, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {"chat_id": chat_id, "text": _clip(text), "disable_web_page_preview": True}
    if reply_markup is not None:
        params["reply_markup"] = reply_markup
    return api.call("sendMessage", params)


def deliver_pending(conn: psycopg.Connection, api: TelegramAPI, *, only_id: int | None = None, limit: int = 20) -> int:
    """Send queued outbox rows. Returns how many were sent."""
    with conn.transaction():
        # A sender that died mid-send: an ambiguous outcome, handled by each row's policy.
        conn.execute(
            """UPDATE telegram_outbox SET status = 'pending', ambiguous_retries = ambiguous_retries + 1,
                      error = 'interrupted while sending; sending once more (at_least_once)'
                WHERE status = 'sending' AND claimed_at < now() - make_interval(secs => %s)
                  AND policy = %s AND ambiguous_retries < %s""",
            (STALE_SENDING_S, delivery.AT_LEAST_ONCE, delivery.AMBIGUOUS_RETRIES),
        )
        conn.execute(
            """UPDATE telegram_outbox SET status = 'unknown', error = 'interrupted while sending; not resent'
                WHERE status = 'sending' AND claimed_at < now() - make_interval(secs => %s)""",
            (STALE_SENDING_S,),
        )
    sent = 0
    for _ in range(limit):
        with conn.transaction():
            row = conn.execute(
                """UPDATE telegram_outbox SET status = 'sending', claimed_at = now(), attempts = attempts + 1
                    WHERE id = (SELECT id FROM telegram_outbox
                                 WHERE status = 'pending' AND (%(only)s::bigint IS NULL OR id = %(only)s)
                                   AND (attempts = 0
                                        OR claimed_at < now() - make_interval(secs => %(step)s * attempts))
                                 ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
                RETURNING *""",
                {"only": only_id, "step": RETRY_STEP_S},
            ).fetchone()
        if row is None:
            break
        try:
            send_now(api, row["chat_id"], delivery.visible_text(row), row["reply_markup"])
        except TelegramError as exc:
            again = 0
            error = f"not retried (permanent): {exc}" if exc.permanent else str(exc)
            if exc.permanent:
                status = "failed"
            elif not exc.ambiguous:
                status = "pending" if row["attempts"] < SEND_ATTEMPTS else "failed"
            elif row["policy"] == delivery.AT_LEAST_ONCE and row["ambiguous_retries"] < delivery.AMBIGUOUS_RETRIES:
                status, again = "pending", 1
            else:
                status = "unknown"
            conn.execute(
                """UPDATE telegram_outbox SET status = %s, error = %s, ambiguous_retries = ambiguous_retries + %s
                    WHERE id = %s""",
                (status, error[:500], again, row["id"]),
            )
            log.warning("telegram outbox %s: %s (%s, %s)", row["id"], exc, status, row["policy"])
            if only_id is not None:
                break
            continue
        conn.execute("UPDATE telegram_outbox SET status = 'sent', sent_at = now(), error = NULL WHERE id = %s", (row["id"],))
        if conversation_id := _conversation_for_chat(conn, row["chat_id"]):
            db.notify_progress(conn, conversation_id, None, "telegram")
        sent += 1
    return sent


def _conversation_for_chat(conn: psycopg.Connection, chat_id: int) -> str | None:
    row = conn.execute("SELECT conversation_id FROM telegram_chats WHERE chat_id = %s", (chat_id,)).fetchone()
    return row["conversation_id"] if row else None


def _extract_code(text: str) -> str | None:
    words = text.strip().split()
    if words and words[0].split("@", 1)[0].lower() in ("/start", "/link"):
        words = words[1:]
    if len(words) != 1:
        return None
    code = words[0].strip().upper()
    if len(code) != CODE_LENGTH or any(c not in CODE_ALPHABET for c in code):
        return None
    return code


def handle_update(conn: psycopg.Connection, update: dict[str, Any]) -> str:
    """Handle one update inside the caller's transaction. Returns what happened (for logs and tests)."""
    msg = update.get("message")
    if not isinstance(msg, dict):
        return "ignored: not a message"
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if chat.get("type") != "private" or not isinstance(chat_id, int):
        return "ignored: not a private chat"
    text = msg.get("text")
    linked = conn.execute("SELECT * FROM telegram_chats WHERE chat_id = %s", (chat_id,)).fetchone()
    if linked is None:
        code = _extract_code(text) if isinstance(text, str) else None
        if code is None:
            return "ignored: unlinked chat"
        # Serializes one chat's guesses, so concurrent pollers cannot both slip under the cap.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"aoa-link:{chat_id}",))
        wrong = conn.execute(
            """SELECT count(*) AS n FROM telegram_link_failures
                WHERE chat_id = %s AND created_at > now() - interval '1 hour'""",
            (chat_id,),
        ).fetchone()["n"]
        if wrong >= LINK_GUESSES_PER_HOUR:
            return "ignored: unlinked chat, too many wrong codes"  # not checked, so a right guess does not count
        row = conn.execute(
            """UPDATE telegram_link_codes SET used_at = now(), chat_id = %s
                WHERE code_hash = %s AND used_at IS NULL AND expires_at > now()
            RETURNING owner_email""",
            (chat_id, _hash(code)),
        ).fetchone()
        if row is None:
            conn.execute("DELETE FROM telegram_link_failures WHERE chat_id = %s AND created_at < now() - interval '1 day'",
                         (chat_id,))
            conn.execute("INSERT INTO telegram_link_failures (chat_id) VALUES (%s)", (chat_id,))
            return "ignored: unlinked chat, bad code"
        owner = row["owner_email"]
        conversation_id = f"tg-{secrets.token_hex(6)}"
        conn.execute(
            "INSERT INTO conversations (id, owner_email, title) VALUES (%s, %s, %s)",
            (conversation_id, owner, "Telegram"),
        )
        conn.execute(
            "INSERT INTO telegram_chats (chat_id, owner_email, conversation_id) VALUES (%s, %s, %s)",
            (chat_id, owner, conversation_id),
        )
        queue_message(conn, chat_id, f"Linked to {owner}. Messages you send here go to the agent.",
                      kind="link", owner_email=owner)
        return "linked"

    owner, conversation_id = linked["owner_email"], linked["conversation_id"]
    if not isinstance(text, str) or not text.strip():
        queue_message(conn, chat_id, "Only text messages are supported.", kind="info", owner_email=owner)
        return "rejected: not text"
    if text.strip().split("@", 1)[0].lower() == "/start":
        queue_message(conn, chat_id, "This chat is linked. Send a message to talk to the agent.",
                      kind="info", owner_email=owner)
        return "info: already linked"
    text = text.strip()[: config.MAX_MESSAGE_CHARS]
    problem = _send_problem(conn, owner)
    if problem:
        queue_message(conn, chat_id, problem, kind="info", owner_email=owner)
        return "rejected: " + problem
    event_id = db.enqueue(conn, conversation_id, text, source="telegram", reply_chat_id=chat_id)
    return f"enqueued {event_id}"


def _send_problem(conn: psycopg.Connection, owner: str) -> str | None:
    from agent.web import store
    from agent.web.settings import WebSettings

    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"aoa-user:{owner}",))
    try:
        store._check_rate_limit(conn, WebSettings.from_config(), owner)
    except store.Rejected as exc:
        return exc.message
    return budget.status(conn, owner).exceeded_message()


def poll_once(conn: psycopg.Connection, api: TelegramAPI, timeout_s: int = POLL_TIMEOUT_S) -> int:
    """One getUpdates call. Each update is handled, and the offset advanced, in one transaction."""
    row = conn.execute("SELECT update_offset FROM telegram_state WHERE id = 1").fetchone()
    offset = row["update_offset"] if row else 0
    from agent import approvals

    updates = api.call(
        "getUpdates", {"offset": offset, "timeout": timeout_s, "allowed_updates": ["message", "callback_query"]},
        timeout_s=timeout_s + 10,
    )
    for update in updates:
        answer = None
        with conn.transaction():
            if "callback_query" in update:
                outcome, answer = approvals.handle_callback(conn, update["callback_query"])
            else:
                outcome = handle_update(conn, update)
            conn.execute(
                """INSERT INTO telegram_state (id, update_offset) VALUES (1, %(o)s)
                   ON CONFLICT (id) DO UPDATE SET update_offset = GREATEST(telegram_state.update_offset, %(o)s)""",
                {"o": update["update_id"] + 1},
            )
        if answer is not None:
            _answer_button(api, update["callback_query"], answer)
        # Never log message text; the chat id is enough to trace an update.
        source = update.get("message") or (update.get("callback_query") or {}).get("message") or {}
        chat = (source.get("chat") or {}).get("id")
        log.info("telegram update %s from chat %s: %s", update.get("update_id"), chat, outcome.split(":", 1)[0])
    return len(updates)


def _answer_button(api: TelegramAPI, query: dict[str, Any], text: str) -> None:
    """Stop the button's spinner and remove the buttons. Best effort: the decision is already stored."""
    message = query.get("message") or {}
    try:
        api.call("answerCallbackQuery", {"callback_query_id": query.get("id"), "text": text[:200]})
        api.call("editMessageReplyMarkup", {"chat_id": (message.get("chat") or {}).get("id"),
                                            "message_id": message.get("message_id"),
                                            "reply_markup": {"inline_keyboard": []}})
    except TelegramError as exc:
        log.warning("telegram: could not answer a button press: %s", exc)


def run_poller(conn: psycopg.Connection, api: TelegramAPI, stop: threading.Event | None = None) -> None:
    if not conn.execute("SELECT pg_try_advisory_lock(%s) AS ok", (_POLLER_LOCK,)).fetchone()["ok"]:
        raise TelegramError("another Telegram poller is already running on this database")
    backoff = 1.0
    while stop is None or not stop.is_set():
        try:
            deliver_pending(conn, api)
            poll_once(conn, api)
            deliver_pending(conn, api)
            backoff = 1.0
        except TelegramError as exc:
            log.error("telegram: %s; retrying in %.0f s", exc, backoff)
            if stop is not None and stop.wait(backoff):
                break
            if stop is None:
                threading.Event().wait(backoff)
            backoff = min(backoff * 2, 60.0)
