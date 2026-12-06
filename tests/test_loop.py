import copy
import json
import time
from typing import Any

from anthropic.types import Message, TextBlock, ToolUseBlock, Usage

from agent.llm import AnthropicLLM, LLMResponse
from agent.loop import MAX_TOOL_OUTPUT_CHARS, SYSTEM_PROMPT, TOOLS, run, truncate
from agent.sandbox import EnvironmentInfo, LocalSandbox, format_environment, parse_probe


def make_message(*blocks: Any, stop_reason: str, usage: Usage) -> Message:
    return Message(
        id="msg_fake",
        type="message",
        role="assistant",
        model="fake-model",
        content=list(blocks),
        stop_reason=stop_reason,
        stop_sequence=None,
        usage=usage,
    )


def make_response(
    *blocks: Any,
    stop_reason: str,
    input_tokens: int = 10,
    output_tokens: int = 5,
    cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0,
) -> LLMResponse:
    usage = Usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_input_tokens=cache_creation_input_tokens,
        cache_read_input_tokens=cache_read_input_tokens,
    )
    return LLMResponse(
        raw=make_message(*blocks, stop_reason=stop_reason, usage=usage),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_input_tokens=cache_creation_input_tokens,
        cache_read_input_tokens=cache_read_input_tokens,
    )


def bash_call(tool_id: str, command: str) -> ToolUseBlock:
    return ToolUseBlock(type="tool_use", id=tool_id, name="bash", input={"command": command})


class FakeLLM:
    """Returns scripted responses in order and records the messages it was sent."""

    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[list[dict[str, Any]]] = []
        self.systems: list[str] = []

    def token_bound(self, system, messages, tools):
        response = self._responses[0] if self._responses else None
        if response is None:
            return 100, 100
        return (response.input_tokens + response.cache_creation_input_tokens + response.cache_read_input_tokens,
                response.output_tokens)

    def complete(self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        self.calls.append(copy.deepcopy(messages))
        self.systems.append(system)
        assert self._responses, "FakeLLM ran out of scripted responses"
        return self._responses.pop(0)


def read_transcript(path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_one_tool_call_then_end_turn(tmp_path):
    sandbox = LocalSandbox(tmp_path / "ws", require_approval=False)
    llm = FakeLLM(
        [
            make_response(
                TextBlock(type="text", text="Let me check."),
                bash_call("toolu_1", "echo hello"),
                stop_reason="tool_use",
                input_tokens=100,
                output_tokens=20,
                cache_creation_input_tokens=50,
            ),
            make_response(
                TextBlock(type="text", text="It printed hello."),
                stop_reason="end_turn",
                input_tokens=150,
                output_tokens=8,
                cache_read_input_tokens=40,
            ),
        ]
    )

    result = run("say hello", sandbox, llm, runs_dir=tmp_path / "runs")

    assert result.final_answer == "It printed hello."
    assert result.stop_reason == "end_turn"
    assert result.steps == 2
    assert (result.input_tokens, result.output_tokens) == (250, 28)

    # The second model call sees the tool result for the first call's tool_use id.
    tool_result = llm.calls[1][-1]["content"][0]
    assert tool_result["type"] == "tool_result"
    assert tool_result["tool_use_id"] == "toolu_1"
    assert "exit_code: 0" in tool_result["content"]
    assert "hello" in tool_result["content"]

    records = read_transcript(result.transcript_path)
    assert [r["step_no"] for r in records] == [1, 2]
    first = records[0]
    assert set(first) == {
        "run_id",
        "step_no",
        "timestamp",
        "model_output",
        "tool_results",
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "latency_ms",
    }
    assert (first["cache_creation_input_tokens"], first["cache_read_input_tokens"]) == (50, 0)
    assert (records[1]["cache_creation_input_tokens"], records[1]["cache_read_input_tokens"]) == (0, 40)
    assert first["model_output"]["tool_calls"] == [
        {"id": "toolu_1", "name": "bash", "input": {"command": "echo hello"}}
    ]
    assert first["model_output"]["text"] == ["Let me check."]
    assert "hello" in first["tool_results"][0]["output"]
    assert set(first["tool_results"][0]) == {"tool_use_id", "name", "is_error", "output", "exec_ms", "wall_ms"}
    assert records[1]["tool_results"] == []
    assert records[1]["model_output"]["stop_reason"] == "end_turn"


def test_max_steps_cap(tmp_path):
    sandbox = LocalSandbox(tmp_path / "ws", require_approval=False)
    llm = FakeLLM(
        [make_response(bash_call(f"toolu_{i}", "true"), stop_reason="tool_use") for i in range(10)]
    )

    result = run("loop forever", sandbox, llm, max_steps=3, runs_dir=tmp_path / "runs")

    assert result.steps == 3
    assert result.stop_reason == "max_steps"
    assert result.final_answer == ""
    assert len(llm.calls) == 3
    assert len(read_transcript(result.transcript_path)) == 3


def test_tool_error_is_reported_to_model(tmp_path):
    sandbox = LocalSandbox(tmp_path / "ws", require_approval=False)
    llm = FakeLLM(
        [
            make_response(
                ToolUseBlock(type="tool_use", id="toolu_1", name="read_file", input={"path": "../outside.txt"}),
                stop_reason="tool_use",
            ),
            make_response(TextBlock(type="text", text="Can't read that."), stop_reason="end_turn"),
        ]
    )

    run("read outside", sandbox, llm, runs_dir=tmp_path / "runs")

    tool_result = llm.calls[1][-1]["content"][0]
    assert tool_result["is_error"] is True
    assert "PathOutsideSandboxError" in tool_result["content"]


def test_truncate_keeps_head_and_tail():
    text = "H" * 8_000 + "M" * 8_000 + "T" * 8_000
    out = truncate(text)
    assert len(out) <= MAX_TOOL_OUTPUT_CHARS
    assert out.startswith("H" * 100)
    assert out.endswith("T" * 100)
    assert "[... truncated" in out
    assert truncate("short") == "short"

class _FakeClient:
    """Stands in for anthropic.Anthropic; returns one canned Message."""

    def __init__(self, message: Message) -> None:
        self._message = message
        self.messages = self

    def create(self, **_: Any) -> Message:
        return self._message


def test_anthropic_client_has_explicit_timeout_and_no_retries(monkeypatch):
    from agent import config

    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test-key-not-used")
    client = AnthropicLLM()._client
    try:
        assert client.timeout == 120.0
        assert client.max_retries == 0
    finally:
        client.close()


def test_anthropic_llm_cache_usage_defaults_to_zero():
    message = make_message(
        TextBlock(type="text", text="hi"),
        stop_reason="end_turn",
        usage=Usage(input_tokens=7, output_tokens=2),  # cache fields absent -> None
    )
    response = AnthropicLLM(model="fake-model", client=_FakeClient(message)).complete("", [], [])
    assert (response.input_tokens, response.output_tokens) == (7, 2)
    assert (response.cache_creation_input_tokens, response.cache_read_input_tokens) == (0, 0)


def test_anthropic_llm_cache_usage_passed_through():
    message = make_message(
        TextBlock(type="text", text="hi"),
        stop_reason="end_turn",
        usage=Usage(
            input_tokens=7,
            output_tokens=2,
            cache_creation_input_tokens=300,
            cache_read_input_tokens=1200,
        ),
    )
    response = AnthropicLLM(model="fake-model", client=_FakeClient(message)).complete("", [], [])
    assert (response.cache_creation_input_tokens, response.cache_read_input_tokens) == (300, 1200)

def test_tool_timing_excludes_approval_wait(tmp_path):
    def slow_yes(_prompt: str) -> str:
        time.sleep(0.3)  # the user taking a moment to approve
        return "y"

    sandbox = LocalSandbox(tmp_path / "ws", input_fn=slow_yes)
    llm = FakeLLM(
        [
            make_response(bash_call("toolu_1", "true"), stop_reason="tool_use"),
            make_response(TextBlock(type="text", text="ok"), stop_reason="end_turn"),
        ]
    )

    result = run("run true", sandbox, llm, runs_dir=tmp_path / "runs")

    tool_result = read_transcript(result.transcript_path)[0]["tool_results"][0]
    assert tool_result["wall_ms"] >= 300
    assert tool_result["exec_ms"] < 200
    assert tool_result["exec_ms"] <= tool_result["wall_ms"]


def test_edit_file_tool_success_and_errors_go_back_to_model(tmp_path):
    sandbox = LocalSandbox(tmp_path / "ws", require_approval=False)
    sandbox.write_file("cfg.txt", "debug = false\nlevel = 1\nlevel = 1\n")
    llm = FakeLLM(
        [
            make_response(
                ToolUseBlock(type="tool_use", id="toolu_1", name="edit_file",
                             input={"path": "cfg.txt", "old": "debug = false", "new": "debug = true"}),
                ToolUseBlock(type="tool_use", id="toolu_2", name="edit_file",
                             input={"path": "cfg.txt", "old": "level = 1", "new": "level = 2"}),
                ToolUseBlock(type="tool_use", id="toolu_3", name="edit_file",
                             input={"path": "cfg.txt", "old": "verbose", "new": "quiet"}),
                ToolUseBlock(type="tool_use", id="toolu_4", name="edit_file",
                             input={"path": "../outside.txt", "old": "a", "new": "b"}),
                stop_reason="tool_use",
            ),
            make_response(TextBlock(type="text", text="done"), stop_reason="end_turn"),
        ]
    )

    run("edit config", sandbox, llm, runs_dir=tmp_path / "runs")

    results = {r["tool_use_id"]: r for r in llm.calls[1][-1]["content"]}
    assert results["toolu_1"]["is_error"] is False
    assert results["toolu_1"]["content"] == "edited cfg.txt: replaced 1 occurrence"
    assert results["toolu_2"]["is_error"] is True
    assert "found 2 times in cfg.txt" in results["toolu_2"]["content"]
    assert results["toolu_3"]["is_error"] is True
    assert "EditError: old text not found in cfg.txt" in results["toolu_3"]["content"]
    assert results["toolu_4"]["is_error"] is True
    assert "PathOutsideSandboxError" in results["toolu_4"]["content"]
    assert sandbox.read_file("cfg.txt") == "debug = true\nlevel = 1\nlevel = 1\n"


def test_tool_descriptions_steer_small_edits_to_edit_file():
    by_name = {tool["name"]: tool for tool in TOOLS}
    assert set(by_name) == {"bash", "read_file", "edit_file", "write_file"}
    assert by_name["edit_file"]["input_schema"]["required"] == ["path", "old", "new"]
    assert "Preferred for small changes" in by_name["edit_file"]["description"]
    assert "only for new files or full rewrites" in by_name["write_file"]["description"]
    assert "prefer edit_file" in by_name["bash"]["description"]


class ProbedSandbox(LocalSandbox):
    """A local sandbox that reports a probed Debian container, as DockerSandbox would."""

    def environment(self) -> str:
        probe = 'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\naarch64\nPython 3.12.16\nsed (GNU sed) 4.9\n'
        return format_environment(
            EnvironmentInfo(**parse_probe(probe), network=False, cwd="/workspace")  # type: ignore[arg-type]
        )


def test_environment_block_leads_the_system_prompt(tmp_path):
    sandbox = ProbedSandbox(tmp_path / "ws", require_approval=False)
    llm = FakeLLM(
        [
            make_response(bash_call("toolu_1", "true"), stop_reason="tool_use"),
            make_response(TextBlock(type="text", text="ok"), stop_reason="end_turn"),
        ]
    )

    run("hi", sandbox, llm, runs_dir=tmp_path / "runs")

    first, second = llm.systems
    assert first.startswith("Environment:\n- OS: Debian GNU/Linux 13 (trixie), aarch64\n")
    assert "- Network: off" in first and "- Working directory: /workspace" in first
    assert first.endswith(SYSTEM_PROMPT)
    assert second == first  # same prefix on every call, so it stays cacheable


def test_local_sandbox_system_prompt_uses_host_environment(tmp_path):
    sandbox = LocalSandbox(tmp_path / "ws", require_approval=False)
    llm = FakeLLM([make_response(TextBlock(type="text", text="ok"), stop_reason="end_turn")])
    run("hi", sandbox, llm, runs_dir=tmp_path / "runs")
    assert llm.systems[0].startswith(sandbox.environment() + "\n\n")

def test_history_thinking_is_dropped_but_current_turn_thinking_is_kept(tmp_path):
    from anthropic.types import ThinkingBlock

    history = [
        {"role": "user", "content": "earlier"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "old", "signature": "sig-old"},
                                          {"type": "text", "text": "earlier answer"}]},
        {"role": "user", "content": "more"},
        {"role": "assistant", "content": [{"type": "redacted_thinking", "data": "x"}]},
    ]
    thinking = ThinkingBlock(type="thinking", thinking="now", signature="sig-now")
    llm = FakeLLM([
        make_response(thinking, ToolUseBlock(type="tool_use", id="t1", name="bash", input={"command": "true"}),
                      stop_reason="tool_use"),
        make_response(TextBlock(type="text", text="done"), stop_reason="end_turn"),
    ])
    result = run("next", LocalSandbox(tmp_path / "ws", require_approval=False), llm, runs_dir=tmp_path,
                 history=history)
    assert result.final_answer == "done"
    first, second = llm.calls
    sent = json.dumps(first)
    assert "sig-old" not in sent and "redacted_thinking" not in sent
    assert first[1]["content"] == [{"type": "text", "text": "earlier answer"}]
    assert first[3]["content"] == [{"type": "text", "text": "(no text)"}]
    assert "sig-now" in json.dumps(second)  # the current turn's tool loop keeps its own thinking
    assert history[1]["content"][0]["signature"] == "sig-old"  # the caller's history is not modified
