"""Command-line entry point.

    agent run "<task>" [--sandbox local|docker|firecracker]   one-off task, no database
    agent enqueue --conversation <id> "<text>"       queue an event for a conversation
    agent worker --once | --loop [--sandbox ...]     process queued events
    agent show --conversation <id>                   print a conversation's history and action log
    agent web [--dev-user EMAIL]                     run the web server
    agent dev                                        run a loopback dev server and Docker worker
    agent telegram link [--user EMAIL] [--dev]       print a one-time code that links a Telegram chat
    agent telegram run [--dev]                       long-poll Telegram and deliver replies

`uv run python -m agent.cli ...` works too. A bare task (no subcommand) means `run`.
"""

import argparse
import json
import logging
import logging.handlers
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import anthropic
import psycopg

from agent import config, db
from agent.llm import AnthropicLLM
from agent.loop import run
from agent.firecracker import FIRECRACKER_HIBERNATE_MODES, FirecrackerSandbox
from agent.sandbox import HIBERNATE_MODES, DockerSandbox, LocalSandbox, Sandbox

COMMANDS = ("run", "enqueue", "worker", "show", "web", "dev", "telegram")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] not in COMMANDS and not argv[0].startswith("-"):
        argv.insert(0, "run")

    parser = argparse.ArgumentParser(prog="agent", description="Always-on coding agent.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run the agent once on a task (no database).")
    p_run.add_argument("task", help="What the agent should do.")
    _add_agent_options(p_run, default_sandbox="local")
    p_run.add_argument(
        "--conversation", default="run", help="Conversation whose Docker or Firecracker sandbox to use (default: run)."
    )

    p_enqueue = sub.add_parser("enqueue", help="Queue an event for a conversation.")
    p_enqueue.add_argument("--conversation", required=True, help="Conversation ID.")
    p_enqueue.add_argument("text", help="Event payload, given to the agent as a user message.")

    p_worker = sub.add_parser("worker", help="Process queued events, one turn per event.")
    mode = p_worker.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="Process one event, then exit.")
    mode.add_argument("--loop", action="store_true", help="Wait for events forever (LISTEN/NOTIFY).")
    p_worker.add_argument("--lease", type=float, default=db.DEFAULT_LEASE_S, help="Lease length in seconds.")
    p_worker.add_argument(
        "--concurrency", type=int, default=1, help="With --loop: run this many worker processes (default: 1)."
    )
    p_worker.add_argument("--log-file", type=Path, help="Also log to this file (rotated at 10 MB, 5 kept).")
    _add_agent_options(p_worker, default_sandbox="docker")

    p_show = sub.add_parser("show", help="Print a conversation's history and action log.")
    p_show.add_argument("--conversation", required=True, help="Conversation ID.")

    p_web = sub.add_parser("web", help="Run the web server.")
    p_web.add_argument("--host", default=config.WEB_HOST, help=f"Address to bind (default: {config.WEB_HOST}).")
    p_web.add_argument("--port", type=int, help=f"Port (default: WEB_PORT={config.WEB_PORT}; dev mode: WEB_PORT+1).")
    p_web.add_argument(
        "--dev-user",
        metavar="EMAIL",
        help="Local development only: sign every request in as EMAIL instead of checking Cloudflare Access. "
        "Refused unless bound to loopback on a port other than WEB_PORT.",
    )
    p_web.add_argument("--log-file", type=Path, help="Also log to this file (rotated at 10 MB, 5 kept).")

    p_dev = sub.add_parser("dev", help="Run the local web app and Docker worker on a separate database.")
    p_dev.add_argument("--port", type=int, default=config.WEB_PORT + 1)

    p_tg = sub.add_parser("telegram", help="Telegram channel: link a chat, or run the poller.")
    tg_sub = p_tg.add_subparsers(dest="telegram_command", required=True)
    p_link = tg_sub.add_parser("link", help="Print a one-time code; send it to the bot to link your chat.")
    p_link.add_argument("--user", help="Email of the user to link (default: the only ALLOWED_EMAILS entry).")
    p_link.add_argument("--dev", action="store_true", help="Use DEV_DATABASE_URL; the user defaults to dev@localhost.")
    p_tg_run = tg_sub.add_parser("run", help="Long-poll getUpdates and deliver queued replies.")
    p_tg_run.add_argument("--dev", action="store_true", help="Use DEV_DATABASE_URL.")
    p_tg_run.add_argument("--log-file", type=Path, help="Also log to this file (rotated at 10 MB, 5 kept).")

    args = parser.parse_args(argv)
    commands = {"run": _cmd_run, "enqueue": _cmd_enqueue, "worker": _cmd_worker, "show": _cmd_show,
                "web": _cmd_web, "dev": _cmd_dev, "telegram": _cmd_telegram}
    return commands[args.command](args)


def _add_agent_options(p: argparse.ArgumentParser, default_sandbox: str) -> None:
    p.add_argument(
        "--sandbox",
        choices=("local", "docker", "firecracker"),
        default=default_sandbox,
        help=(
            f"Where commands run (default: {default_sandbox}). docker: one container per conversation; "
            "firecracker: one microVM per conversation (firecracker/setup.sh). Neither asks for approval."
        ),
    )
    p.add_argument(
        "--no-approval", action="store_true",
        help="Local sandbox only: run shell commands without asking first. agent run only; the worker refuses it."
    )
    p.add_argument("--max-steps", type=int, default=20, help="Maximum model calls per turn (default: 20).")
    p.add_argument(
        "--hibernate",
        choices=sorted(set(HIBERNATE_MODES) | set(FIRECRACKER_HIBERNATE_MODES)),
        default=None,
        help=(
            f"What to do with the sandbox after a turn (default: {config.SANDBOX_HIBERNATE}). "
            "docker: stop | pause | none; firecracker: snapshot (= stop) | pause | none."
        ),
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
    elif args.sandbox == "firecracker":
        sandbox = FirecrackerSandbox(args.conversation)
        wake = sandbox.ensure_running()
        print(f"sandbox: microVM {sandbox.name} ({wake.kind} in {wake.wake_ms} ms)")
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
        if isinstance(sandbox, (DockerSandbox, FirecrackerSandbox)):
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
        event_id = db.enqueue(conn, args.conversation, args.text, source="cli")
    print(f"enqueued event {event_id} on conversation {args.conversation}")
    return 0


def _cmd_worker(args: argparse.Namespace) -> int:
    # Imported here so `agent run` works without the database layer.
    from agent import worker

    if not config.ANTHROPIC_API_KEY:
        print("ANTHROPIC_API_KEY is not set. Add it to .env.", file=sys.stderr)
        return 1
    if refusal := _local_worker_refusal(args):
        print(refusal, file=sys.stderr)
        return 2
    setup_logging(args.log_file)
    if args.loop and args.concurrency > 1:
        return _supervise_workers(args)
    # launchd stops a job with SIGTERM. As KeyboardInterrupt it reaches process_one's
    # handler, which hands the event back now instead of when its lease expires.
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)

    sandbox: worker.SandboxSource
    if args.sandbox == "docker":
        sandbox = lambda conversation_id: DockerSandbox(conversation_id)  # noqa: E731 - one container per conversation
    elif args.sandbox == "firecracker":
        sandbox = lambda conversation_id: FirecrackerSandbox(conversation_id)  # noqa: E731 - one microVM per conversation
    else:
        sandbox = LocalSandbox(require_approval=not args.no_approval)
    llm = AnthropicLLM()
    telegram_api = _telegram_api()
    options: dict[str, Any] = {"lease_s": args.lease, "max_steps": args.max_steps, "hibernate_mode": args.hibernate,
                               "telegram_api": telegram_api}
    with db.connect() as conn:
        db.apply_schema(conn)
        if args.once:
            event = worker.process_one(conn, sandbox, llm, **options)
            if event is None:
                print("no event to process")
            return 0
        # Every worker process runs a scheduler; the database makes each due time fire once.
        from agent import schedules

        stop = threading.Event()
        scheduler = threading.Thread(
            target=schedules.run_scheduler, args=(None, stop), kwargs={"api": telegram_api},
            name="scheduler", daemon=True,
        )
        scheduler.start()
        with db.connect(autocommit=True) as listen_conn:
            try:
                worker.run_forever(
                    conn, listen_conn, sandbox, llm,
                    docker_idle_hours=config.SANDBOX_IDLE_HOURS if args.sandbox == "docker" else None,
                    **options,
                )
            except KeyboardInterrupt:
                return 130
            finally:
                stop.set()
    return 0


def _telegram_api():
    from agent import telegram

    return telegram.TelegramClient() if config.TELEGRAM_BOT_TOKEN else None


def _cmd_telegram(args: argparse.Namespace) -> int:
    from agent import telegram

    database = None
    if args.dev:
        database = _dev_database()
        if database is None:
            return 2
    if args.telegram_command == "link":
        user = args.user or ("dev@localhost" if args.dev else None)
        if user is None and len(config.ALLOWED_EMAILS) == 1:
            user = config.ALLOWED_EMAILS[0]
        if user is None:
            print("Give --user EMAIL (ALLOWED_EMAILS does not name exactly one user).", file=sys.stderr)
            return 2
        with db.connect(database) as conn:
            db.apply_schema(conn)
            code = telegram.create_link_code(conn, user)
        where = "your bot"
        if config.TELEGRAM_BOT_TOKEN:
            try:
                where = f"https://t.me/{telegram.TelegramClient().call('getMe', {})['username']}"
            except telegram.TelegramError:
                pass
        print(f"Send this code to {where} within {telegram.CODE_TTL_MIN} minutes: {code}")
        return 0
    if not config.TELEGRAM_BOT_TOKEN:
        print("TELEGRAM_BOT_TOKEN is not set. Add it to .env.", file=sys.stderr)
        return 1
    setup_logging(args.log_file)
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
    with db.connect(database) as conn:
        db.apply_schema(conn)
        try:
            telegram.run_poller(conn, telegram.TelegramClient())
        except telegram.TelegramError as exc:
            print(f"telegram: {exc}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 130
    return 0


def dev_mode_problem(host: str, port: int, prod_port: int) -> str | None:
    """Why dev mode must not start with this binding, or None if it may."""
    if host not in LOOPBACK_HOSTS:
        return f"dev mode only binds to loopback ({', '.join(LOOPBACK_HOSTS)}), not {host}"
    if port == prod_port:
        return f"dev mode can't use WEB_PORT ({prod_port}), the port the Cloudflare tunnel points at"
    return None


def _cmd_web(args: argparse.Namespace) -> int:
    import uvicorn

    from agent.web.app import create_app
    from agent.web.settings import WebSettings

    setup_logging(args.log_file)
    port = args.port or (config.WEB_PORT + 1 if args.dev_user else config.WEB_PORT)
    database = None
    if args.dev_user:
        problem = dev_mode_problem(args.host, port, config.WEB_PORT)
        if problem:
            print(f"refusing to start: {problem}", file=sys.stderr)
            return 2
        database = _dev_database()
        if database is None:
            return 2
    app = create_app(WebSettings.from_config(dev_user=args.dev_user), database_url=database)
    uvicorn.run(
        app, host=args.host, port=port, proxy_headers=False, server_header=False,
        timeout_graceful_shutdown=5, log_config=None,
    )
    return 0


def _dev_database() -> str | None:
    from psycopg.conninfo import conninfo_to_dict

    database = os.getenv("DEV_DATABASE_URL") or "postgresql:///always_on_agent_dev"
    try:
        dbname = conninfo_to_dict(database).get("dbname")
        if dbname and dbname != conninfo_to_dict(config.DATABASE_URL).get("dbname"):
            return database
    except psycopg.Error:
        pass
    print("DEV_DATABASE_URL must name a different database from DATABASE_URL.", file=sys.stderr)
    return None


def _cmd_dev(args: argparse.Namespace) -> int:
    host = "127.0.0.1"
    problem = dev_mode_problem(host, args.port, config.WEB_PORT)
    if problem or not 0 < args.port < 65536:
        print(f"refusing to start: {problem or 'invalid port'}", file=sys.stderr)
        return 2
    # Require a separate database even when DATABASE_URL points at a production deployment.
    database = _dev_database()
    if database is None:
        return 2
    if not config.ANTHROPIC_API_KEY:
        print("ANTHROPIC_API_KEY is required by the development worker.", file=sys.stderr)
        return 1
    try:
        with db.connect(database) as conn:
            db.apply_schema(conn)
    except psycopg.Error:
        print("Cannot connect to DEV_DATABASE_URL. Start PostgreSQL and create the development database.", file=sys.stderr)
        return 1
    env = {**os.environ, "SANDBOX_NETWORK": "none", "SANDBOX_HIBERNATE": "stop", "AGENT_DEV_MODE": "1"}
    base = [sys.executable, "-m", "agent.cli"]
    commands = [
        ([*base, "web", "--host", host, "--port", str(args.port), "--dev-user", "dev@localhost"], env),
        ([*base, "worker", "--loop", "--sandbox", "docker"], {**env, "DATABASE_URL": database}),
    ]
    if config.TELEGRAM_BOT_TOKEN:
        commands.append(([*base, "telegram", "run", "--dev"], env))
    print(f"Developer app: http://{host}:{args.port}/ (Ctrl-C to stop all processes)", flush=True)
    procs: list[subprocess.Popen] = []
    try:
        signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
        for command, child_env in commands:
            procs.append(subprocess.Popen(command, env=child_env, start_new_session=True))
        while all(p.poll() is None for p in procs):
            time.sleep(0.25)
        print("A development process exited; stopping the other.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
        for p in procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()


def _local_worker_refusal(args: argparse.Namespace) -> str | None:
    """Why this worker must not run on the local sandbox, or None.

    A worker answers Telegram and web messages and its turns read web pages, so a page can ask for any
    shell command. The local sandbox does not confine that shell: it runs as this user, next to .env.
    Approval at the terminal is then the only safeguard, so the worker needs one it can actually ask.
    """
    if args.sandbox != "local":
        return None
    if args.no_approval:
        return ("--sandbox local --no-approval is refused for the worker: its turns read web pages and the local "
                "shell is not confined, so a page could run any command as you and read .env. "
                "Use --sandbox docker or firecracker, or agent run for a one-off local task.")
    if args.loop and args.concurrency > 1:
        return "--sandbox local asks for approval at this terminal, so it cannot be shared by several workers."
    if not sys.stdin.isatty():
        return ("--sandbox local asks for approval at the terminal, and stdin is not one, so every command would "
                "be denied. Use --sandbox docker or firecracker for a background worker.")
    return None


def setup_logging(log_file: Path | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(log_file, maxBytes=10_000_000, backupCount=5))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(process)d %(levelname)s %(message)s", handlers=handlers)


def _raise_keyboard_interrupt(signum: int, frame: Any) -> None:
    raise KeyboardInterrupt(f"signal {signum}")


def _supervise_workers(args: argparse.Namespace) -> int:
    """Run args.concurrency single worker processes. If one exits, stop the rest and exit 1,
    so the service manager restarts the whole set."""
    child = [sys.executable, "-m", "agent.cli", "worker", "--loop", "--sandbox", args.sandbox,
             "--lease", str(args.lease), "--max-steps", str(args.max_steps)]
    if args.hibernate:
        child += ["--hibernate", args.hibernate]
    if args.no_approval:
        child.append("--no-approval")
    log = logging.getLogger("agent.supervisor")
    procs = []
    for slot in range(1, args.concurrency + 1):
        command = child.copy()
        if path := args.log_file:
            child_log = path.with_name(f"{path.stem}.worker-{slot}{path.suffix}")
            command += ["--log-file", str(child_log)]
        procs.append(subprocess.Popen(command))
    log.info("started %s worker processes: %s", len(procs), [p.pid for p in procs])
    stopping = False

    def on_sigterm(signum: int, frame: Any) -> None:
        nonlocal stopping
        stopping = True
        for p in procs:
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)

    signal.signal(signal.SIGTERM, on_sigterm)
    try:
        while all(p.poll() is None for p in procs):
            time.sleep(0.5)
    except KeyboardInterrupt:
        stopping = True  # Ctrl-C in a terminal already reached the children through the process group
    crashed = not stopping
    if crashed:
        dead = [p.pid for p in procs if p.poll() is not None]
        log.error("worker process(es) %s exited; stopping the others", dead)
        on_sigterm(signal.SIGTERM, None)
    for p in procs:
        try:
            p.wait(timeout=30)
        except subprocess.TimeoutExpired:
            p.kill()
    return 1 if crashed else 0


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
