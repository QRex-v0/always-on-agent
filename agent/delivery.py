"""Delivery policies for external actions: messages that leave the system.

A send can fail in two ways. A definite failure (connection refused, HTTP 4xx) means Telegram
did not act, so it is retried with backoff under every policy. An ambiguous outcome (timeout,
connection reset, HTTP 5xx, an unreadable reply, or a sender that died mid-send) means the
message may have arrived. The action's policy decides what happens then:

- at_least_once: send once more, then stop. Every copy starts with "#<outbox id>", so a
  duplicate is recognizable.
- at_most_once: mark it 'unknown'. It is never resent automatically; the Activity view shows
  it so the owner can say whether it arrived.

The registry is code. The model chooses a tool's arguments, never the policy, and an action
type that is not listed here is at_most_once.
"""

from types import MappingProxyType
from typing import Any

AT_LEAST_ONCE = "at_least_once"
AT_MOST_ONCE = "at_most_once"
AMBIGUOUS_RETRIES = 1  # at_least_once: extra sends after an ambiguous outcome

# Action type -> policy. The action type of a Telegram message is its outbox kind.
POLICIES = MappingProxyType({
    "notify": AT_LEAST_ONCE,    # the owner asked to be told; a visible duplicate beats a lost alert
    "answer": AT_MOST_ONCE,     # reply to a Telegram message
    "error": AT_MOST_ONCE,      # "your turn failed"
    "approval": AT_MOST_ONCE,   # schedule change request; if lost, it expires and nothing changes
    "link": AT_MOST_ONCE,       # chat linked confirmation
    "budget": AT_MOST_ONCE,     # scheduled runs skipped, over budget
    "info": AT_MOST_ONCE,       # short status replies
})


def policy_for(action: str) -> str:
    return POLICIES.get(action, AT_MOST_ONCE)


def visible_text(row: dict[str, Any]) -> str:
    """The text as sent: at_least_once copies carry their outbox id."""
    if row.get("policy") == AT_LEAST_ONCE:
        return f"#{row['id']} {row['text']}"
    return row["text"]
