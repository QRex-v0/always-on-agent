"""Command-line entry point: uv run python -m agent.cli "<task>" [--no-approval]"""

import argparse
import sys

import anthropic

from agent import config
from agent.llm import AnthropicLLM
from agent.loop import run
from agent.sandbox import LocalSandbox


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m agent.cli", description="Run the agent on a task.")
    parser.add_argument("task", help="What the agent should do.")
    parser.add_argument("--no-approval", action="store_true", help="Run shell commands without asking first.")
    parser.add_argument("--max-steps", type=int, default=20, help="Maximum model calls (default: 20).")
    args = parser.parse_args(argv)

    if not config.ANTHROPIC_API_KEY:
        print("ANTHROPIC_API_KEY is not set. Add it to .env.", file=sys.stderr)
        return 1

    sandbox = LocalSandbox(require_approval=not args.no_approval)
    llm = AnthropicLLM()
    print(f"model: {llm.model}")
    print(f"sandbox: {sandbox.root}")

    try:
        result = run(args.task, sandbox, llm, max_steps=args.max_steps)
    except anthropic.APIError as exc:
        print(f"API error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print("\n=== Final answer ===")
    print(result.final_answer or f"(none; stopped by {result.stop_reason})")
    print("\n=== Summary ===")
    print(f"steps used:  {result.steps}/{args.max_steps} (stop: {result.stop_reason})")
    print(f"tokens:      {result.input_tokens} input / {result.output_tokens} output")
    print(f"wall time:   {result.wall_time_s:.1f}s")
    print(f"transcript:  {result.transcript_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
