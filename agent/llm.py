"""Thin wrapper over the Anthropic Messages API with tool use."""

from dataclasses import dataclass
from typing import Any, Protocol

import anthropic
from anthropic.types import Message

from agent import config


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
    def __init__(
        self,
        model: str | None = None,
        max_tokens: int = 4096,
        client: anthropic.Anthropic | None = None,
    ) -> None:
        self.model = model or config.AGENT_MODEL
        self.max_tokens = max_tokens
        self._client = client or anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)

    def complete(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> LLMResponse:
        raw = self._client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=system,
            messages=messages,
            tools=tools,
        )
        usage = raw.usage
        return LLMResponse(
            raw=raw,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_creation_input_tokens=getattr(usage, "cache_creation_input_tokens", None) or 0,
            cache_read_input_tokens=getattr(usage, "cache_read_input_tokens", None) or 0,
        )
