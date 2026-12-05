"""Thin wrapper over the Anthropic Messages API with tool use."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import anthropic
from anthropic.types import Message

from agent import config

ANTHROPIC_TIMEOUT_S = 120.0


@dataclass(frozen=True)
class LLMResponse:
    raw: Message
    input_tokens: int
    output_tokens: int
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0


class LLM(Protocol):
    def complete(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> LLMResponse: ...


class AnthropicLLM:
    # The loop passes on_text= only to models that set this, so scripted test models need no change.
    streams_text = True

    def __init__(
        self,
        model: str | None = None,
        max_tokens: int = 4096,
        client: anthropic.Anthropic | None = None,
    ) -> None:
        self.model = model or config.AGENT_MODEL
        self.max_tokens = max_tokens
        self._client = client or anthropic.Anthropic(
            api_key=config.ANTHROPIC_API_KEY, max_retries=0, timeout=ANTHROPIC_TIMEOUT_S,
        )

    def token_bound(self, system, messages, tools) -> tuple[int, int]:
        estimate = self._client.messages.count_tokens(
            model=self.model, system=system, messages=messages, tools=tools,
        ).input_tokens
        # The count endpoint is an estimate. Pad for provider-added tokens and drift.
        return (estimate * 5 + 3) // 4 + 256, self.max_tokens

    def complete(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], None] | None = None,
    ) -> LLMResponse:
        """One model call. With on_text, the response is streamed and each text delta is passed to it."""
        params: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": system,
            "messages": messages,
            "tools": tools,
        }
        if on_text is None:
            raw = self._client.messages.create(**params)
        else:
            with self._client.messages.stream(**params) as stream:
                for text in stream.text_stream:
                    on_text(text)
                raw = stream.get_final_message()
        usage = raw.usage
        return LLMResponse(
            raw=raw,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_creation_input_tokens=getattr(usage, "cache_creation_input_tokens", None) or 0,
            cache_read_input_tokens=getattr(usage, "cache_read_input_tokens", None) or 0,
        )
