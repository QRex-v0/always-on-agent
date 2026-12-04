"""Command-line entry point.

    agent run "<task>" [--sandbox local|docker]      one-off task, no database
    agent enqueue --conversation <id> "<text>"       queue an event for a conversation
    agent worker --once | --loop [--sandbox ...]     process queued events
    agent show --conversation <id>                   print a conversation's history and action log

`--thread` is still accepted as a deprecated alias for `--conversation`.

`uv run python -m agent.cli ...` works too. A bare task (no subcommand) means `run`.
"""

import argparse
import json
import logging
import sys
from typing import Any

import anthropic

from agent import config, db
from agent.llm import AnthropicLLM
from agent.loop import run
from agent.sandbox import HIBERNATE_MODES, DockerSandbox, LocalSandbox, Sandbox

COMMANDS = ("run", "enqueue", "worker", "show")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] not in COMMANDS and not argv[0].startswith("-"):
        argv.insert(0, "run")

    parser = argparse.ArgumentParser(prog="agent", description="Always-on coding agent.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run the agent once on a task (no database).")
    p_run.add_argument("task", help="What the agent should do.")
    _add_agent_options(p_run, default_sandbox="local")
    _add_conversation_option(
        p_run, required=False, default="run", help="Conversation whose Docker sandbox to use (default: run)."
    )

    p_enqueue = sub.add_parser("enqueue", help="Queue an event for a conversation.")
    _add_conversation_option(p_enqueue, required=True, default=None, help="Conversation ID.")
    p_enqueue.add_argument("text", help="Event payload, given to the agent as a user message.")

    p_worker = sub.add_parser("worker", help="Process queued events, one turn per event.")
    mode = p_worker.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="Process one event, then exit.")
    mode.add_argument("--loop", action="store_true", help="Wait for events forever (LISTEN/NOTIFY).")
    p_worker.add_argument("--lease", type=float, default=db.DEFAULT_LEASE_S, help="Lease length in seconds.")
    _add_agent_options(p_worker, default_sandbox="docker")

    p_show = sub.add_parser("show", help="Print a conversation's history and action log.")
    _add_conversation_option(p_show, required=True, default=None, help="Conversation ID.")

    args = parser.parse_args(argv)
    if getattr(args, "conversation_required", False) and not args.conversation:
        parser.error(f"{args.command}: the following arguments are required: --conversation")
    return {"run": _cmd_run, "enqueue": _cmd_enqueue, "worker": _cmd_worker, "show": _cmd_show}[args.command](args)


class _DeprecatedAlias(argparse.Action):
    """A hidden old spelling of an option: stores into the new option's dest and warns."""

    def __call__(self, parser, namespace, values, option_string=None):
        print(f"warning: {option_string} is deprecated; use --conversation", file=sys.stderr)
        setattr(namespace, self.dest, values)


def _add_conversation_option(p: argparse.ArgumentParser, *, required: bool, default: str | None, help: str) -> None:
    # Not argparse-required, so the hidden --thread alias can satisfy it; main() checks instead.
    p.add_argument("--conversation", default=default, help=help)
    p.add_argument("--thread", dest="conversation", action=_DeprecatedAlias, help=argparse.SUPPRESS)
    p.set_defaults(conversation_required=required)


def _add_agent_options(p: argparse.ArgumentParser, default_sandbox: str) -> None:
    p.add_argument(
        "--sandbox",
        choices=("local", "docker"),
        default=default_sandbox,
        help=f"Where commands run (default: {default_sandbox}). docker: one container per conversation, no approval prompt.",
    )
    p.add_argument(
        "--no-approval", action="store_true", help="Local sandbox only: run shell commands without asking first."
    )
    p.add_argument("--max-steps", type=int, default=20, help="Maximum model calls per turn (default: 20).")
    p.add_argument(
        "--hibernate",
        choices=HIBERNATE_MODES,
        default=None,
        help=f"Docker sandbox only: what to do with the container after a turn (default: {config.SANDBOX_HIBERNATE}).",
    )


def _cmd_run(args: argparse.Namespace) -> int:
    if not config.ANTHROPIC_API_KEY:
        print("ANTHROPIC_API_KEY is not set. Add it to .env.", file=sys.stderr)
        return 1

    sandbox: Sandbox
    if args.sandbox == "docker":
        sandbox = DockerSandbox(args.conversation)
        wake = sandbox.ensure_running()
        print(f"sandbox: container {sandbox.name} ({wake.kind} in {wake.wake_ms} ms), workspace {sandbox.root}")
    else:
        sandbox = LocalSandbox(require_approval=not args.no_approval)
        print(f"sandbox: {sandbox.root}")
    llm = AnthropicLLM()
    print(f"model: {llm.model}")

    try:
        result = run(args.task, sandbox, llm, max_steps=args.max_steps)
    except anthropic.APIError as exc:
        print(f"API error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        if isinstance(sandbox, DockerSandbox):
            sandbox.hibernate(args.hibernate)

    print("\n=== Final answer ===")
    print(result.final_answer or f"(none; stopped by {result.stop_reason})")
    print("\n=== Summary ===")
    print(f"steps used:  {result.steps}/{args.max_steps} (stop: {result.stop_reason})")
    print(f"tokens:      {result.input_tokens} input / {result.output_tokens} output")
    print(f"wall time:   {result.wall_time_s:.1f}s")
    print(f"transcript:  {result.transcript_path}")
    return 0


def _cmd_enqueue(args: argparse.Namespace) -> int:
    with db.connect() as conn:
        db.apply_schema(conn)
        event_id = db.enqueue(conn, args.conversation, args.text)
    print(f"enqueued event {event_id} on conversation {args.conversation}")
    return 0


def _cmd_worker(args: argparse.Namespace) -> int:
    # Imported here so `agent run` works without the database layer.
    from agent import worker

    if not config.ANTHROPIC_API_KEY:
        print("ANTHROPIC_API_KEY is not set. Add it to .env.", file=sys.stderr)
        return 1
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    sandbox: worker.SandboxSource
    if args.sandbox == "docker":
        sandbox = lambda conversation_id: DockerSandbox(conversation_id)  # noqa: E731 - one container per conversation
    else:
        sandbox = LocalSandbox(require_approval=not args.no_approval)
    llm = AnthropicLLM()
    options: dict[str, Any] = {"lease_s": args.lease, "max_steps": args.max_steps, "hibernate_mode": args.hibernate}
    with db.connect() as conn:
        db.apply_schema(conn)
        if args.once:
            event = worker.process_one(conn, sandbox, llm, **options)
            if event is None:
                print("no event to process")
            return 0
        with db.connect(autocommit=True) as listen_conn:
            try:
                worker.run_forever(conn, listen_conn, sandbox, llm, **options)
            except KeyboardInterrupt:
                return 130
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    with db.connect() as conn:
        db.apply_schema(conn)
        events = db.conversation_events(conn, args.conversation)
        messages = db.conversation_messages(conn, args.conversation)
        actions = db.conversation_actions(conn, args.conversation)
        calls = db.conversation_llm_calls(conn, args.conversation)
        totals = db.conversation_token_totals(conn, args.conversation)

    print(f"=== Conversation {args.conversation}: {len(events)} event(s) ===")
    for e in events:
        line = f"event {e['id']}: {e['status']}, attempts={e['attempts']}, payload={_short(e['payload'])}"
        if e["error"]:
            line += f", error={_short(e['error'])}"
        print(line)
        claim = (
            f"{(e['claimed_at'] - e['created_at']).total_seconds() * 1000:.0f} ms"
            if e["claimed_at"]
            else "not claimed"
        )
        wake = f"{e['sandbox_wake_kind']} in {e['sandbox_wake_ms']} ms" if e["sandbox_wake_kind"] else "n/a"
        print(f"    enqueue->claim: {claim}, sandbox wake: {wake}")

    print(f"\n=== Messages ({len(messages)}) ===")
    for m in messages:
        print(f"[{m['seq']}] {m['role']} (event {m['event_id']}): {_render_content(m['content'])}")

    print(f"\n=== Action log ({len(actions)}) ===")
    for a in actions:
        print(
            f"#{a['id']} event {a['event_id']} step {a['step_no']} {a['kind']}:{a['tool']} {a['status']} "
            f"exec_ms={a['exec_ms']} wall_ms={a['wall_ms']}"
        )
        print(f"    args:   {_short(json.dumps(a['args'], ensure_ascii=False))}")
        print(f"    result: {_short(a['result'] or '')}")

    print(f"\n=== Model calls ({len(calls)}) ===")
    for e in events:
        event_calls = [c for c in calls if c["event_id"] == e["id"]]
        if not event_calls:
            continue
        print(f"event {e['id']}:")
        for c in event_calls:
            print(
                f"  step {c['step_no']} {c['model']} stop={c['stop_reason']} latency_ms={c['latency_ms']} "
                f"{_format_tokens(c)}"
            )
        print(f"  event total: {_format_tokens(db.sum_tokens(event_calls))}")
    print(f"\nconversation total: {_format_tokens(totals)}")
    return 0


def _format_tokens(t: dict[str, Any]) -> str:
    return (
        f"in={t['input_tokens'] or 0} out={t['output_tokens'] or 0} "
        f"cache_write={t['cache_creation_input_tokens'] or 0} cache_read={t['cache_read_input_tokens'] or 0}"
    )


def _render_content(content: Any) -> str:
    if isinstance(content, str):
        return _short(content)
    parts = []
    for block in content:
        kind = block.get("type")
        if kind == "text":
            parts.append(_short(block["text"]))
        elif kind == "tool_use":
            parts.append(f"<tool_use {block['name']} {_short(json.dumps(block['input'], ensure_ascii=False))}>")
        elif kind == "tool_result":
            parts.append(f"<tool_result {_short(str(block.get('content', '')))}>")
        else:
            parts.append(f"<{kind}>")
    return " | ".join(parts)


def _short(text: str, limit: int = 200) -> str:
    text = text.replace("\n", "\\n")
    return text if len(text) <= limit else text[: limit - 3] + "..."


if __name__ == "__main__":
    raise SystemExit(main())
