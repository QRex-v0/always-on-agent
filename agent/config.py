"""Configuration loaded from the project's .env file and the environment."""

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent

load_dotenv(PROJECT_ROOT / ".env")


def _get_str(name: str) -> str | None:
    # A copied .env.example leaves variables present but empty; treat those as unset.
    value = os.getenv(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _get_float(name: str, default: float) -> float:
    value = _get_str(name)
    if value is None:
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _get_int(name: str, default: int) -> int:
    value = _get_str(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _get_list(name: str) -> tuple[str, ...]:
    """A comma-separated list, lowercased, with empty items dropped."""
    value = _get_str(name) or ""
    return tuple(item.strip().lower() for item in value.split(",") if item.strip())


ANTHROPIC_API_KEY: str | None = _get_str("ANTHROPIC_API_KEY")
OPENAI_API_KEY: str | None = _get_str("OPENAI_API_KEY")
OPENROUTER_API_KEY: str | None = _get_str("OPENROUTER_API_KEY")
DAILY_BUDGET_USD: float = _get_float("DAILY_BUDGET_USD", 5.0)
AGENT_MODEL: str = _get_str("AGENT_MODEL") or "claude-sonnet-5-5"
DATABASE_URL: str = _get_str("DATABASE_URL") or "postgresql:///always_on_agent"
TEST_DATABASE_URL: str = _get_str("TEST_DATABASE_URL") or "postgresql:///always_on_agent_test"
SANDBOX_IMAGE: str = _get_str("SANDBOX_IMAGE") or "python:3.12-slim"
SANDBOX_NETWORK: str = _get_str("SANDBOX_NETWORK") or "none"
SANDBOX_HIBERNATE: str = _get_str("SANDBOX_HIBERNATE") or "stop"
# The Firecracker daemon in the Lima VM (firecracker/setup.sh), forwarded to the Mac's loopback.
FIRECRACKER_DAEMON: str = _get_str("FIRECRACKER_DAEMON") or "127.0.0.1:7781"

# Cost caps, in USD per day. A day starts at 00:00 in BUDGET_TIMEZONE.
# The global cap covers every model call; DAILY_BUDGET_USD is its older name.
GLOBAL_DAILY_BUDGET_USD: float = _get_float("GLOBAL_DAILY_BUDGET_USD", DAILY_BUDGET_USD)
USER_DAILY_BUDGET_USD: float = _get_float("USER_DAILY_BUDGET_USD", 1.0)
BUDGET_TIMEZONE: str = _get_str("BUDGET_TIMEZONE") or "UTC"
# Prices for AGENT_MODEL in USD per million tokens (defaults: Claude Sonnet 5.5 list prices, Dec 2026).
PRICE_INPUT_PER_MTOK: float = _get_float("PRICE_INPUT_PER_MTOK", 2.0)
PRICE_OUTPUT_PER_MTOK: float = _get_float("PRICE_OUTPUT_PER_MTOK", 10.0)
PRICE_CACHE_WRITE_PER_MTOK: float = _get_float("PRICE_CACHE_WRITE_PER_MTOK", 2.5)
PRICE_CACHE_READ_PER_MTOK: float = _get_float("PRICE_CACHE_READ_PER_MTOK", 0.10)

# Web app. PUBLIC_HOSTNAME is the only place the public hostname lives.
PUBLIC_HOSTNAME: str | None = _get_str("PUBLIC_HOSTNAME")
WEB_HOST: str = _get_str("WEB_HOST") or "127.0.0.1"
WEB_PORT: int = _get_int("WEB_PORT", 8787)
# Cloudflare Access: the team domain (e.g. myteam.cloudflareaccess.com) and the application's AUD tag.
CF_ACCESS_TEAM_DOMAIN: str | None = _get_str("CF_ACCESS_TEAM_DOMAIN")
CF_ACCESS_AUD: str | None = _get_str("CF_ACCESS_AUD")
ALLOWED_EMAILS: tuple[str, ...] = _get_list("ALLOWED_EMAILS")
RATE_LIMIT_PER_MINUTE: int = _get_int("RATE_LIMIT_PER_MINUTE", 5)
RATE_LIMIT_PER_HOUR: int = _get_int("RATE_LIMIT_PER_HOUR", 60)
MAX_MESSAGE_CHARS: int = _get_int("MAX_MESSAGE_CHARS", 8000)
MAX_CONVERSATIONS_PER_USER: int = max(1, _get_int("MAX_CONVERSATIONS_PER_USER", 50))
SANDBOX_IDLE_HOURS: int = max(1, _get_int("SANDBOX_IDLE_HOURS", 24))
# Disk space each Docker sandbox workspace may use (the Firecracker data disk is 4 GiB).
SANDBOX_WORKSPACE_MB: int = max(1, _get_int("SANDBOX_WORKSPACE_MB", 4096))

# Set by `agent dev` for its child processes; relaxes the schedule minimum interval.
DEV_MODE: bool = (_get_str("AGENT_DEV_MODE") or "") == "1"

# Telegram bot (long polling; no public URL needed).
TELEGRAM_BOT_TOKEN: str | None = _get_str("TELEGRAM_BOT_TOKEN")
NOTIFY_PER_HOUR: int = max(1, _get_int("NOTIFY_PER_HOUR", 10))

# Schedules. Cron expressions are read in SCHEDULE_TIMEZONE.
SCHEDULE_TIMEZONE: str = _get_str("SCHEDULE_TIMEZONE") or BUDGET_TIMEZONE
SCHEDULE_MIN_INTERVAL_MIN: int = 5 if DEV_MODE else max(15, _get_int("SCHEDULE_MIN_INTERVAL_MIN", 15))
MAX_SCHEDULES_PER_USER: int = max(1, _get_int("MAX_SCHEDULES_PER_USER", 10))

# fetch tool, run by the worker on the host. Only these domains (and their subdomains) can be fetched.
FETCH_ALLOWED_DOMAINS: tuple[str, ...] = _get_list("FETCH_ALLOWED_DOMAINS")
FETCH_TIMEOUT_S: float = _get_float("FETCH_TIMEOUT_S", 10.0)
FETCH_MAX_BYTES: int = _get_int("FETCH_MAX_BYTES", 2_000_000)
