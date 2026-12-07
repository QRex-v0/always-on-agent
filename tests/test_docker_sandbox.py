"""DockerSandbox tests. They need a running Docker daemon and the sandbox image; otherwise they skip."""

import json
import os
import subprocess
import time
import uuid

import pytest
from anthropic.types import TextBlock

from agent import config, db
from agent.sandbox import DockerSandbox, PathOutsideSandboxError, sanitize_conversation_id
from agent.worker import process_one, reap_idle_docker
from test_progress import conn
from test_loop import FakeLLM, bash_call, make_response


def _docker_skip_reason() -> str | None:
    try:
        info = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True, timeout=20)
    except FileNotFoundError:
        return "Docker unavailable: the docker CLI is not on PATH"
    except subprocess.TimeoutExpired:
        return "Docker unavailable: docker info timed out"
    if info.returncode != 0:
        return f"Docker daemon not reachable: {info.stderr.strip()[:200]}"
    image = subprocess.run(["docker", "image", "inspect", config.SANDBOX_IMAGE], capture_output=True, timeout=20)
    if image.returncode != 0:
        return f"sandbox image {config.SANDBOX_IMAGE} not present; run: docker pull {config.SANDBOX_IMAGE}"
    return None


_SKIP_REASON = _docker_skip_reason()
needs_docker = pytest.mark.skipif(_SKIP_REASON is not None, reason=_SKIP_REASON or "")


@pytest.fixture
def make_sandbox(tmp_path):
    created: list[DockerSandbox] = []

    def make(label: str) -> DockerSandbox:
        sandbox = DockerSandbox(f"test-{uuid.uuid4().hex[:8]}-{label}", workspaces_dir=tmp_path / "workspaces")
        created.append(sandbox)
        return sandbox

    yield make
    for sandbox in created:
        sandbox.remove()


def _container_cmdlines(name: str) -> list[str]:
    # The image has no `ps` (procps isn't installed), so read /proc directly.
    script = 'for p in /proc/[0-9]*; do tr "\\0" " " < "$p/cmdline"; echo; done'
    out = subprocess.run(["docker", "exec", name, "sh", "-c", script], capture_output=True, text=True, check=True)
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def _inspect(name: str) -> dict:
    out = subprocess.run(["docker", "container", "inspect", name], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)[0]


@needs_docker
def test_idle_cleanup_preserves_workspace_and_skips_queued_turns(conn, make_sandbox):
    idle, queued = make_sandbox("idle"), make_sandbox("queued")
    sandboxes = {s.conversation_id: s for s in (idle, queued)}
    for sandbox in sandboxes.values():
        conn.execute("INSERT INTO conversations (id, owner_email, title) VALUES (%s, 'a@example.com', 'test')",
                     (sandbox.conversation_id,))
        sandbox.ensure_running()
        sandbox.write_file("keep.txt", "persistent")
        sandbox.hibernate("stop")
    db.enqueue(conn, queued.conversation_id, "queued message")
    conn.execute("UPDATE conversations SET last_activity_at = now() - interval '2 days'")

    assert reap_idle_docker(conn, sandboxes.__getitem__, 24) == 1
    assert idle.status() is None and queued.status() == "exited"
    assert reap_idle_docker(conn, sandboxes.__getitem__, 24) == 0
    assert idle.ensure_running().kind == "created"
    assert idle.read_file("keep.txt") == "persistent"


def test_sanitize_conversation_id():
    assert sanitize_conversation_id("conversation-1_a.b") == "conversation-1_a.b"
    assert sanitize_conversation_id("a/b") != sanitize_conversation_id("a:b")
    for unsafe in ("a/b", "../../etc", "..", "user@example.com", "x" * 200, "日本"):
        slug = sanitize_conversation_id(unsafe)
        assert "/" not in slug and slug not in (".", "..")
        assert len(slug) <= 63
        assert sanitize_conversation_id(unsafe) == slug  # stable


# (a)
@needs_docker
def test_conversations_are_isolated(make_sandbox):
    a, b = make_sandbox("a"), make_sandbox("b")
    a.ensure_running()
    b.ensure_running()

    assert a.exec("echo from-a > a.txt").exit_code == 0
    assert a.exec("cat a.txt").stdout == "from-a\n"
    assert (a.root / "a.txt").read_text() == "from-a\n"

    seen_from_b = b.exec("ls -A /workspace; cat a.txt")
    assert seen_from_b.exit_code != 0
    assert "a.txt" not in seen_from_b.stdout
    with pytest.raises(FileNotFoundError):
        b.read_file("a.txt")


# (b)
@needs_docker
def test_no_secrets_in_container(make_sandbox, monkeypatch):
    monkeypatch.setenv("FAKE_PROVIDER_API_KEY", "should-not-leak")
    monkeypatch.setenv("FAKE_TOKEN", "should-not-leak")
    sandbox = make_sandbox("env")
    sandbox.ensure_running()

    result = sandbox.exec("env")
    assert result.exit_code == 0
    names = [line.split("=", 1)[0] for line in result.stdout.splitlines() if "=" in line]
    # Plain booleans so a failure can't print the env dump.
    leaked = [n for n in names if any(word in n.upper() for word in ("KEY", "TOKEN", "SECRET"))]
    assert leaked == []
    assert "should-not-leak" not in result.stdout

    listing = sandbox.exec("ls -A /workspace; test ! -e /workspace/.env && echo no-env-file")
    assert listing.stdout.strip() == "no-env-file"


# (c)
@needs_docker
def test_timeout_kills_processes_inside_container(make_sandbox):
    sandbox = make_sandbox("timeout")
    sandbox.ensure_running()

    started = time.monotonic()
    result = sandbox.exec("sleep 30 & sleep 30; wait", timeout_s=1)
    elapsed = time.monotonic() - started

    time.sleep(0.2)
    survivors = [cmd for cmd in _container_cmdlines(sandbox.name) if cmd.startswith("sleep 30")]
    assert survivors == []
    assert result.exit_code == -1
    assert "timed out after 1s" in result.stderr
    assert elapsed < 5


# (d)
@needs_docker
def test_gnu_sed_in_place(make_sandbox):
    sandbox = make_sandbox("sed")
    sandbox.ensure_running()
    sandbox.write_file("f", "a\n")

    result = sandbox.exec("sed -i 's/a/b/' f")

    assert result.exit_code == 0, result.stderr
    assert sandbox.read_file("f") == "b\n"


# (e)
@needs_docker
def test_lifecycle_wake_kinds(make_sandbox):
    sandbox = make_sandbox("life")

    assert sandbox.ensure_running().kind == "created"
    assert sandbox.ensure_running().kind == "already_running"

    sandbox.hibernate("stop")
    assert sandbox.status() == "exited"
    wake = sandbox.ensure_running()
    assert wake.kind == "started"
    assert wake.wake_ms >= 0

    sandbox.hibernate("pause")
    assert sandbox.status() == "paused"
    assert sandbox.ensure_running().kind == "unpaused"

    sandbox.hibernate("none")
    assert sandbox.ensure_running().kind == "already_running"

    sandbox.write_file("keep.txt", "kept")
    sandbox.remove()
    assert sandbox.status() is None
    assert sandbox.ensure_running().kind == "created"
    assert sandbox.exec("cat keep.txt").stdout == "kept"  # the workspace outlives the container

    with pytest.raises(ValueError):
        sandbox.hibernate("freeze")


@needs_docker
def test_container_limits_and_no_network(make_sandbox):
    sandbox = make_sandbox("limits")
    sandbox.ensure_running()

    info = _inspect(sandbox.name)
    host = info["HostConfig"]
    assert host["NetworkMode"] == "none"
    assert host["Memory"] == 1024**3
    assert host["NanoCpus"] == 1_000_000_000
    assert host["PidsLimit"] == 256
    assert info["Config"]["Cmd"] == ["sleep", "infinity"]
    image_env = json.loads(
        subprocess.run(
            ["docker", "image", "inspect", "--format", "{{json .Config.Env}}", config.SANDBOX_IMAGE],
            capture_output=True, text=True, check=True,
        ).stdout
    )
    assert sorted(info["Config"]["Env"]) == sorted(image_env)  # nothing added by us

    probe = sandbox.exec("python -c \"import socket; socket.create_connection(('1.1.1.1', 53), 2)\"")
    assert probe.exit_code != 0


@needs_docker
def test_container_runs_unprivileged(make_sandbox):
    sandbox = make_sandbox("unpriv")
    sandbox.ensure_running()

    info = _inspect(sandbox.name)
    host = info["HostConfig"]
    assert info["Config"]["User"] == f"{os.getuid()}:{os.getgid()}"
    assert host["CapDrop"] == ["ALL"] and not host["CapAdd"]
    assert any(opt.startswith("no-new-privileges") for opt in host["SecurityOpt"] or [])
    assert host["ReadonlyRootfs"] is True
    assert host["Privileged"] is False

    status = sandbox.exec("id -u; grep -E '^(CapEff|CapBnd|NoNewPrivs):' /proc/self/status").stdout.split()
    assert status == [str(os.getuid()), "CapEff:", "0" * 16, "CapBnd:", "0" * 16, "NoNewPrivs:", "1"]
    assert os.getuid() != 0
    assert sandbox.exec("touch /etc/x").exit_code != 0  # read-only root filesystem
    # What commands still need: /tmp, and the workspace both ways.
    assert sandbox.exec("echo t > /tmp/t && python3 -c 'import tempfile; tempfile.mkdtemp()'").exit_code == 0
    sandbox.write_file("from-host.txt", "a\n")
    assert sandbox.exec("sed -i s/a/b/ from-host.txt && echo c > from-container.txt").exit_code == 0
    assert sandbox.read_file("from-host.txt") == "b\n"
    assert (sandbox.root / "from-container.txt").stat().st_uid == os.getuid()


@needs_docker
def test_container_from_older_version_is_recreated(make_sandbox):
    # A container created before the current flags (here: as root, all default
    # capabilities) must not keep running with them; the workspace survives.
    sandbox = make_sandbox("upgrade")
    sandbox.write_file("keep.txt", "kept")
    subprocess.run(
        ["docker", "run", "--detach", "--init", "--name", sandbox.name, "--label", "always-on-agent.conversation",
         "--network", "none", "--volume", f"{sandbox.root}:/workspace", "--workdir", "/workspace",
         config.SANDBOX_IMAGE, "sleep", "infinity"],
        capture_output=True, check=True,
    )
    assert sandbox.exec("id -u").stdout.strip() == "0"

    assert sandbox.ensure_running().kind == "created"
    assert sandbox.exec("id -u").stdout.strip() == str(os.getuid())
    assert sandbox.read_file("keep.txt") == "kept"
    assert sandbox.ensure_running().kind == "already_running"


@needs_docker
def test_file_tools_stay_confined(make_sandbox, tmp_path):
    sandbox = make_sandbox("paths")
    sandbox.ensure_running()
    (tmp_path / "secret.txt").write_text("top secret")

    with pytest.raises(PathOutsideSandboxError):
        sandbox.read_file("../secret.txt")
    with pytest.raises(PathOutsideSandboxError):
        sandbox.write_file("../../x.txt", "x")
    # A symlink the model creates inside the container must not let file tools escape on the host.
    assert sandbox.exec(f"ln -s {tmp_path / 'secret.txt'} link && ln -s /etc/passwd pw").exit_code == 0
    for link in ("link", "pw"):
        with pytest.raises(PathOutsideSandboxError):
            sandbox.read_file(link)


@needs_docker
def test_worker_wakes_and_hibernates_conversation_container(tmp_path):
    with db.connect(config.TEST_DATABASE_URL) as conn:
        db.apply_schema(conn)
        conn.execute("TRUNCATE llm_calls, action_log, messages, events RESTART IDENTITY CASCADE")
        conversation_id = f"test-{uuid.uuid4().hex[:8]}-worker"
        sandboxes: list[DockerSandbox] = []

        def factory(tid: str) -> DockerSandbox:
            sandboxes.append(DockerSandbox(tid, workspaces_dir=tmp_path / "workspaces"))
            return sandboxes[-1]

        try:
            first = db.enqueue(conn, conversation_id, "write a file")
            llm = FakeLLM(
                [
                    make_response(bash_call("toolu_1", "echo hi > out.txt && hostname"), stop_reason="tool_use"),
                    make_response(TextBlock(type="text", text="done"), stop_reason="end_turn"),
                ]
            )
            process_one(conn, factory, llm, runs_dir=tmp_path, hibernate_mode="stop")

            row = conn.execute("SELECT * FROM events WHERE id = %s", (first,)).fetchone()
            assert row["status"] == "done"
            assert row["sandbox_wake_kind"] == "created"
            assert row["sandbox_wake_ms"] > 0
            assert row["claimed_at"] >= row["created_at"]
            assert sandboxes[0].status() == "exited"
            assert (sandboxes[0].root / "out.txt").read_text() == "hi\n"
            action = conn.execute("SELECT status, result FROM action_log").fetchone()
            assert action["status"] == "done" and "exit_code: 0" in action["result"]

            second = db.enqueue(conn, conversation_id, "again")
            process_one(conn, factory, FakeLLM([make_response(TextBlock(type="text", text="ok"), stop_reason="end_turn")]), runs_dir=tmp_path, hibernate_mode="pause")
            row = conn.execute("SELECT * FROM events WHERE id = %s", (second,)).fetchone()
            assert row["sandbox_wake_kind"] == "started"
            assert sandboxes[1].name == sandboxes[0].name
            assert sandboxes[1].status() == "paused"
        finally:
            for sandbox in sandboxes[:1]:
                sandbox.remove()


@needs_docker
def test_probe_runs_on_create_and_feeds_system_prompt(make_sandbox, tmp_path):
    from agent.loop import run

    sandbox = make_sandbox("probe")
    assert sandbox.ensure_running().kind == "created"
    block = sandbox.environment()
    assert "- OS: Debian GNU/Linux" in block
    assert "- sed: GNU" in block
    assert "- Python: 3." in block
    assert "- Network: off" in block
    assert "- Working directory: /workspace" in block
    assert len(block) < 600

    # Kept outside the workspace, so the model can't see or change it.
    assert sandbox._probe_file.exists()
    assert not sandbox._probe_file.is_relative_to(sandbox.root)
    assert ".env_probe" not in sandbox.exec("ls -A /workspace").stdout
    # A new sandbox object for the same conversation reuses the stored probe.
    again = DockerSandbox(sandbox.conversation_id, workspaces_dir=sandbox.root.parent)
    assert again.environment() == block

    llm = FakeLLM([make_response(TextBlock(type="text", text="ok"), stop_reason="end_turn")])
    run("hi", sandbox, llm, runs_dir=tmp_path / "runs")
    assert llm.systems[0].startswith(block + "\n\n")


@needs_docker
def test_edit_file_in_docker_workspace(make_sandbox):
    sandbox = make_sandbox("edit")
    sandbox.ensure_running()
    sandbox.write_file("f.txt", "hello world\n")
    assert sandbox.edit_file("f.txt", "world", "there") == "edited f.txt: replaced 1 occurrence"
    assert sandbox.exec("cat f.txt").stdout == "hello there\n"
