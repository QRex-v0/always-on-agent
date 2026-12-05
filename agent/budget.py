"""Daily cost caps, per user and global, computed from llm_calls.

The worker checks them before every model call; the web server checks them before
enqueueing a message and shows what is left.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_CEILING
from typing import Any
from zoneinfo import ZoneInfo

import psycopg

from agent import config

_MODEL_BUDGET_LOCK = 0x616F6102


class BudgetExceededError(RuntimeError):
    """A daily budget is used up. The message is written for the end user."""


@dataclass(frozen=True)
class Prices:
    input: float
    output: float
    cache_write: float
    cache_read: float

    @classmethod
    def from_config(cls) -> "Prices":
        return cls(
            input=config.PRICE_INPUT_PER_MTOK,
            output=config.PRICE_OUTPUT_PER_MTOK,
            cache_write=config.PRICE_CACHE_WRITE_PER_MTOK,
            cache_read=config.PRICE_CACHE_READ_PER_MTOK,
        )


def call_cost_usd(
    input_tokens: int,
    output_tokens: int,
    cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0,
    prices: Prices | None = None,
) -> float:
    p = prices or Prices.from_config()
    return (
        input_tokens * p.input
        + output_tokens * p.output
        + cache_creation_input_tokens * p.cache_write
        + cache_read_input_tokens * p.cache_read
    ) / 1_000_000


def day_bounds(now: datetime | None = None, tz_name: str | None = None) -> tuple[datetime, datetime]:
    """Start of the current budget day and start of the next one, as aware datetimes."""
    tz = ZoneInfo(tz_name or config.BUDGET_TIMEZONE)
    local = (now or datetime.now(tz)).astimezone(tz)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    # Add a day on the calendar, not 24 h, so DST changes don't shift midnight.
    next_day = (start + timedelta(days=1, hours=12)).replace(hour=0, minute=0, second=0, microsecond=0)
    return start, next_day


# Rows written before cost_usd existed are priced from their tokens at current prices.
_COST_EXPR = """coalesce(c.cost_usd,
    (coalesce(c.input_tokens, 0) * %(p_in)s + coalesce(c.output_tokens, 0) * %(p_out)s
     + coalesce(c.cache_creation_input_tokens, 0) * %(p_cw)s
     + coalesce(c.cache_read_input_tokens, 0) * %(p_cr)s) / 1000000.0)"""


def _price_params(prices: Prices | None) -> dict[str, float]:
    p = prices or Prices.from_config()
    return {"p_in": p.input, "p_out": p.output, "p_cw": p.cache_write, "p_cr": p.cache_read}


def spent_since(conn: psycopg.Connection, since: datetime, owner_email: str | None = None) -> float:
    """USD spent on model calls since `since`, by one user's conversations, or by everyone if owner_email is None."""
    params: dict[str, Any] = {"since": since, **_price_params(None)}
    if owner_email is None:
        sql = f"SELECT coalesce(sum({_COST_EXPR}), 0) AS spent FROM llm_calls c WHERE c.created_at >= %(since)s"
    else:
        params["owner"] = owner_email
        sql = f"""
            SELECT coalesce(sum({_COST_EXPR}), 0) AS spent
              FROM llm_calls c
              JOIN events e ON e.id = c.event_id
              JOIN conversations v ON v.id = e.conversation_id
             WHERE v.owner_email = %(owner)s AND c.created_at >= %(since)s
        """
    return float(conn.execute(sql, params).fetchone()["spent"])


@dataclass(frozen=True)
class BudgetStatus:
    user_spent: float
    user_budget: float
    global_spent: float
    global_budget: float
    resets_at: datetime

    @property
    def user_left(self) -> float:
        return max(0.0, self.user_budget - self.user_spent)

    @property
    def global_left(self) -> float:
        return max(0.0, self.global_budget - self.global_spent)

    @property
    def left(self) -> float:
        """What this user can still spend today: the smaller of their own and the shared remainder."""
        return min(self.user_left, self.global_left)

    def exceeded_message(self, now: datetime | None = None) -> str | None:
        """A user-facing explanation if either budget is used up, else None."""
        reset = _reset_phrase(self.resets_at, now)
        if self.global_spent >= self.global_budget:
            return (
                f"The shared daily budget for all users (${self.global_budget:.2f}) is used up. "
                f"It resets {reset}."
            )
        if self.user_spent >= self.user_budget:
            return (
                f"You've used ${self.user_spent:.2f} of your ${self.user_budget:.2f} daily budget. "
                f"It resets {reset}."
            )
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "user_spent": round(self.user_spent, 4),
            "user_budget": self.user_budget,
            "global_spent": round(self.global_spent, 4),
            "global_budget": self.global_budget,
            "left": round(self.left, 4),
            "resets_at": self.resets_at.isoformat(),
            "exceeded": self.exceeded_message(),
        }


def status(conn: psycopg.Connection, owner_email: str | None, now: datetime | None = None) -> BudgetStatus:
    start, resets_at = day_bounds(now)
    user_spent = spent_since(conn, start, owner_email) if owner_email else 0.0
    return BudgetStatus(
        user_spent=user_spent,
        user_budget=config.USER_DAILY_BUDGET_USD,
        global_spent=spent_since(conn, start, None),
        global_budget=config.GLOBAL_DAILY_BUDGET_USD,
        resets_at=resets_at,
    )


def conversation_owner(conn: psycopg.Connection, conversation_id: str) -> str | None:
    row = conn.execute("SELECT owner_email FROM conversations WHERE id = %s", (conversation_id,)).fetchone()
    return row["owner_email"] if row else None


def check_before_model_call(conn: psycopg.Connection, conversation_id: str) -> None:
    """Raise BudgetExceededError if the conversation's owner, or everyone together, is over today's budget.

    Conversations without an owner (CLI) are held only to the global budget.
    """
    message = status(conn, conversation_owner(conn, conversation_id)).exceeded_message()
    if message:
        raise BudgetExceededError(message)


def reserve_call(conn, event, step_no, model, input_tokens, output_tokens, lease_s) -> int:
    from agent import db

    p = Prices.from_config()
    charge = ((input_tokens * Decimal(str(max(p.input, p.cache_read, p.cache_write)))
               + output_tokens * Decimal(str(p.output))) / 1_000_000).quantize(
                   Decimal("0.000001"), rounding=ROUND_CEILING)
    with conn.transaction():
        conn.execute("SET LOCAL lock_timeout = '2s'")
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_MODEL_BUDGET_LOCK,))
        db.renew_lease(conn, event, lease_s)
        owner = conversation_owner(conn, event["conversation_id"])
        current = status(conn, owner)
        if message := current.exceeded_message():
            raise BudgetExceededError(message)
        for name, cap, spent in (
            ("shared", current.global_budget, current.global_spent),
            ("personal", current.user_budget, current.user_spent),
        ):
            if (name == "shared" or owner) and charge + Decimal(str(spent)) > Decimal(str(cap)):
                raise BudgetExceededError(
                    f"Not enough {name} daily budget for the next model call "
                    f"(requires up to ${charge:.6f}). It resets {_reset_phrase(current.resets_at)}."
                )
        return conn.execute(
            """INSERT INTO llm_calls (event_id, attempt, step_no, model, cost_usd, reserved)
               VALUES (%s, %s, %s, %s, %s, true) RETURNING id""",
            (event["id"], event["attempts"], step_no, model, charge),
        ).fetchone()["id"]


def _reset_phrase(resets_at: datetime, now: datetime | None = None) -> str:
    now = now or datetime.now(resets_at.tzinfo)
    minutes = max(1, round((resets_at - now).total_seconds() / 60))
    hours, mins = divmod(minutes, 60)
    left = f"{hours} h {mins} min" if hours else f"{mins} min"
    return f"at 00:00 {resets_at.tzname()} (in {left})"
