"""Verify provider API keys using only the free "list models" endpoints.

No completion calls are made, so this costs zero tokens.
"""

import re
import time
from typing import Callable

import anthropic
import openai

from agent import config

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_FILTER = ("anthropic", "openai", "amazon")
TIMEOUT_S = 20.0

_KEY_PATTERN = re.compile(r"(sk-[A-Za-z0-9_\-]{4,}|[A-Za-z0-9_\-]{32,})")


def _redact(message: str, secrets: list[str]) -> str:
    # Some SDK error messages echo part of the key; strip anything key-like.
    for secret in secrets:
        if secret:
            message = message.replace(secret, "***")
    return _KEY_PATTERN.sub("***", message)


def _list_anthropic(key: str) -> tuple[list[str], list[str]]:
    client = anthropic.Anthropic(api_key=key, timeout=TIMEOUT_S, max_retries=0)
    return [m.id for m in client.models.list(limit=1000)], []


def _list_openai(key: str) -> tuple[list[str], list[str]]:
    client = openai.OpenAI(api_key=key, timeout=TIMEOUT_S, max_retries=0)
    return [m.id for m in client.models.list()], []


def _list_openrouter(key: str) -> tuple[list[str], list[str]]:
    client = openai.OpenAI(
        base_url=OPENROUTER_BASE_URL, api_key=key, timeout=TIMEOUT_S, max_retries=0
    )
    # OpenRouter's /models is public and accepts any key, so validate it via
    # GET /key first; an invalid key raises openai.AuthenticationError (401).
    info = client.get("/key", cast_to=object)
    data = info.get("data", {}) if isinstance(info, dict) else {}
    # "label" holds a truncated copy of the key, so it is deliberately not shown.
    notes = [
        "Key valid (GET /key)",
        f"free tier: {data.get('is_free_tier')}",
        f"usage: {data.get('usage')}",
        f"limit: {data.get('limit')}",
        f"limit remaining: {data.get('limit_remaining')}",
    ]
    return [m.id for m in client.models.list()], notes


def _check(
    name: str,
    key: str | None,
    lister: Callable[[str], tuple[list[str], list[str]]],
    id_filter: tuple[str, ...] | None = None,
) -> bool | None:
    print(f"== {name} ==")
    if not key:
        print("  SKIP  (key not set)\n")
        return None

    start = time.perf_counter()
    try:
        ids, notes = lister(key)
    except Exception as exc:  # noqa: BLE001 - report any failure without crashing
        latency_ms = (time.perf_counter() - start) * 1000
        secrets = [config.ANTHROPIC_API_KEY, config.OPENAI_API_KEY, config.OPENROUTER_API_KEY]
        print(f"  FAIL  {latency_ms:.0f} ms")
        print(f"  {type(exc).__name__}: {_redact(str(exc), secrets)}\n")
        return False

    latency_ms = (time.perf_counter() - start) * 1000
    print(f"  OK    {latency_ms:.0f} ms  ({len(ids)} models)")
    for note in notes:
        print(f"  {note}")

    shown = sorted(ids)
    if id_filter:
        shown = [i for i in shown if any(f in i.lower() for f in id_filter)]
        print(f"  Showing {len(shown)} IDs containing {', '.join(id_filter)}:")
    for model_id in shown:
        print(f"    {model_id}")
    print()
    return True


def main() -> int:
    results = [
        _check("Anthropic", config.ANTHROPIC_API_KEY, _list_anthropic),
        _check("OpenAI", config.OPENAI_API_KEY, _list_openai),
        _check("OpenRouter", config.OPENROUTER_API_KEY, _list_openrouter, OPENROUTER_FILTER),
    ]
    return 1 if any(r is False for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
