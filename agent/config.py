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
