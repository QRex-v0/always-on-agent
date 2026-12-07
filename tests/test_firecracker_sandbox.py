"""FirecrackerSandbox tests. They need the Firecracker daemon (firecracker/setup.sh); otherwise they skip.

Each test boots its own microVM(s) and removes them afterwards.
"""

import json
import os
import shutil
import subprocess
import time
import uuid

import pytest
from anthropic.types import TextBlock

from agent import config, db
from agent.firecracker import FirecrackerError, FirecrackerSandbox
from agent.sandbox import EditError, PathOutsideSandboxError
from agent.worker import process_one
from test_loop import FakeLLM, bash_call, make_response


def _skip_reason() -> str | None:
    probe = FirecrackerSandbox("skip-probe")
    try:
        probe._call("info", timeout=5)
    except FirecrackerError as exc:
        return f"Firecracker daemon unavailable: {exc}"
    return None


_SKIP_REASON = _skip_reason()
pytestmark = pytest.mark.skipif(_SKIP_REASON is not None, reason=_SKIP_REASON or "")


@pytest.fixture
def make_vm(tmp_path):
    created: list[FirecrackerSandbox] = []

    def make(label: str) -> FirecrackerSandbox:
        sandbox = FirecrackerSandbox(f"test-{uuid.uuid4().hex[:8]}-{label}", probe_dir=tmp_path / "probe")
        created.append(sandbox)
        return sandbox

    yield make
    for sandbox in created:
        sandbox.remove()


def _guest_cmdlines(sandbox: FirecrackerSandbox) -> list[str]:
    script = 'for p in /proc/[0-9]*; do tr "\\0" " " < "$p/cmdline" 2>/dev/null; echo; done'
    out = sandbox.exec(script)
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def test_conversations_are_isolated(make_vm):
    a, b = make_vm("a"), make_vm("b")
    a.ensure_running()
    b.ensure_running()

    assert a.exec("echo from-a > a.txt").exit_code == 0
    assert a.read_file("a.txt") == "from-a\n"
    seen_from_b = b.exec("ls -A /workspace; cat a.txt")
    assert seen_from_b.exit_code != 0
    assert "a.txt" not in seen_from_b.stdout
    with pytest.raises(FileNotFoundError):
        b.read_file("a.txt")
    # Both were cloned from the same template snapshot; their kernel RNGs must still differ.
    random_a = a.exec("cat /proc/sys/kernel/random/uuid; head -c 16 /dev/urandom | od -An -tx1").stdout
    random_b = b.exec("cat /proc/sys/kernel/random/uuid; head -c 16 /dev/urandom | od -An -tx1").stdout
    assert random_a != random_b


# Runs in the Lima VM as root. For each Firecracker PID it reports what the process is
# confined to, then acts as the first VM's UID, in that VM's network namespace, the way
# code that escaped Firecracker would.
_JAIL_PROBE = r"""
import json, os, subprocess, sys

def ns(pid, kind):
    return os.readlink(f"/proc/{pid}/ns/{kind}")

def uid(pid):
    return int(next(l for l in open(f"/proc/{pid}/status") if l.startswith("Uid:")).split()[1])

def as_vm(pid, argv, netns=False):
    cmd = (["nsenter", "-t", str(pid), "-n"] if netns else []) + [
        "setpriv", "--reuid", str(uid(pid)), "--regid", str(uid(pid)), "--clear-groups", "--", *argv]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30)

pids = [int(p) for p in sys.argv[1:]]
gateway = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True).stdout.split()[2]
connect = '''
import socket, sys
for target in sys.argv[1:]:
    host, port = target.rsplit(":", 1)
    try:
        socket.create_connection((host, int(port)), 3).close()
        print(host, "connected")
    except OSError as exc:
        print(host, type(exc).__name__)
'''
targets = ["1.1.1.1:443", f"{gateway}:22", "169.254.169.254:80", "127.0.0.1:7781"]
first = pids[0]
print(json.dumps({
    "host": {"mnt": ns(1, "mnt"), "net": ns(1, "net"), "lima_uid": int(os.environ["SUDO_UID"])},
    "vms": [{"uid": uid(p), "mnt": ns(p, "mnt"), "net": ns(p, "net"), "root": sorted(os.listdir(f"/proc/{p}/root"))}
            for p in pids],
    "sudo": as_vm(first, ["sudo", "-n", "true"]).returncode,
    "token": as_vm(first, ["cat", "/etc/aoa-fc/token"]).returncode,
    "state": as_vm(first, ["ls", "/var/lib/aoa-fc/vms"]).returncode,
    "net": as_vm(first, ["python3", "-c", connect, *targets], netns=True).stdout.splitlines(),
}))
"""


@pytest.mark.skipif(shutil.which("limactl") is None, reason="needs limactl to look inside the Lima VM")
def test_vms_are_jailed(make_vm):
    """A Firecracker escape must not land as the Lima user: per-VM UID, chroot, and no network."""
    a, b = make_vm("jail-a"), make_vm("jail-b")
    a.ensure_running()
    b.ensure_running()
    pids = [str(a.stats()["pid"]), str(b.stats()["pid"])]
    vm = os.environ.get("AOA_FC_VM", "aoa-fc")
    proc = subprocess.run(
        ["limactl", "shell", vm, "--", "sudo", "python3", "-", *pids],
        input=_JAIL_PROBE, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    host, vms = report["host"], report["vms"]

    uids = [v["uid"] for v in vms]
    assert len(set(uids)) == 2, f"VMs share a UID: {uids}"
    assert host["lima_uid"] not in uids and 0 not in uids
    for v in vms:
        assert v["mnt"] != host["mnt"]  # the jailer's own mount namespace and chroot
        assert v["net"] != host["net"]
        assert not {"etc", "home", "usr", "var"} & set(v["root"]), v["root"]
    assert report["sudo"] != 0
    assert report["token"] != 0
    assert report["state"] != 0  # other VMs' disks and snapshots
    assert len(report["net"]) == 4
    assert not [line for line in report["net"] if line.endswith("connected")], report["net"]


def test_no_secrets_in_guest(make_vm, monkeypatch):
    marker = f"should-not-leak-{uuid.uuid4().hex}"
    monkeypatch.setenv("FAKE_PROVIDER_API_KEY", marker)
    monkeypatch.setenv("FAKE_TOKEN", marker)
    sandbox = make_vm("env")
    sandbox.ensure_running()

    result = sandbox.exec("env")
    assert result.exit_code == 0
    names = sorted(line.split("=", 1)[0] for line in result.stdout.splitlines() if "=" in line)
    assert names == ["HOME", "LANG", "PATH", "PWD"]  # the fixed command environment, nothing else
    # Every process in the guest (PID 1 included), and the kernel command line.
    everything = sandbox.exec('cat /proc/cmdline; for p in /proc/[0-9]*; do tr "\\0" "\\n" < "$p/environ"; done')
    assert everything.exit_code == 0
    # Plain booleans so a failure can't print the dump.
    assert marker not in everything.stdout
    assert not any(word in everything.stdout.upper() for word in ("API_KEY", "TOKEN=", "SECRET"))
    # Neither the repo's .env nor the daemon token is in the guest: nothing from the Mac is mounted.
    token = sandbox._token()
    probe = sandbox.exec(f"test ! -e /workspace/.env && ! grep -rqs {token} /workspace /etc /opt /root /tmp && echo clean")
    assert probe.stdout.strip() == "clean"


def test_no_network_device(make_vm):
    sandbox = make_vm("net")
    sandbox.ensure_running()

    assert not sandbox.machine_config().get("network-interfaces")
    assert sandbox.exec("ls /sys/class/net").stdout.split() == ["lo"]
    probe = sandbox.exec("python3 -c \"import socket; socket.create_connection(('1.1.1.1', 53), 2)\"")
    assert probe.exit_code != 0
    assert "Network is unreachable" in probe.stderr
    assert sandbox.exec("python3 -c \"import socket; s=socket.socket(); s.bind(('127.0.0.1', 0))\"").exit_code == 0


def test_resource_limits(make_vm):
    sandbox = make_vm("limits")
    sandbox.ensure_running()

    # 1.5 GiB, touched page by page: more than the VM has. The command dies, the guest agent survives.
    hog = sandbox.exec("python3 -c \"b = bytearray(1536 * 1024**2); b[::4096] = b'x' * len(b[::4096])\"", timeout_s=60)
    assert hog.exit_code != 0
    assert sandbox.exec("echo alive").stdout == "alive\n"
    assert sandbox.exec("nproc").stdout.strip() == "1"
    mem_kib = int(sandbox.exec("awk '/MemTotal/ {print $2}' /proc/meminfo").stdout)
    assert 900 * 1024 < mem_kib <= 1024 * 1024
    machine = sandbox.machine_config()["machine-config"]
    assert machine["vcpu_count"] == 1
    assert machine["mem_size_mib"] == 1024

    # pids.max = 256 for all commands together. Start 300 sleeps, then wait for the
    # timeout, which kills them all and frees the pids again.
    forks = sandbox.exec(
        "python3 -c \"\n"
        "import subprocess, time\n"
        "ok = failed = 0\n"
        "for _ in range(300):\n"
        "    try:\n"
        "        subprocess.Popen(['sleep', '60'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); ok += 1\n"
        "    except BlockingIOError:\n"
        "        failed += 1\n"
        "print(ok, failed, open('/sys/fs/cgroup/cmds/pids.max').read().strip(), flush=True)\n"
        "time.sleep(60)\n"
        "\"",
        timeout_s=15,
    )
    assert forks.exit_code == -1  # ended by the timeout, as planned
    started, failed, limit = forks.stdout.split()
    assert limit == "256"
    assert int(started) < 256 and int(failed) > 0
    assert int(started) + int(failed) == 300
    assert sandbox.exec("echo alive").stdout == "alive\n"


def test_timeout_kills_whole_process_tree(make_vm):
    sandbox = make_vm("timeout")
    sandbox.ensure_running()

    started = time.monotonic()
    # `setsid` puts one sleep in a new session and process group, out of reach of a
    # process-group kill (what `timeout -s KILL` in DockerSandbox does).
    result = sandbox.exec("setsid sleep 30 & nohup sleep 30 >/dev/null 2>&1 & sleep 30; wait", timeout_s=1)
    elapsed = time.monotonic() - started

    assert result.exit_code == -1
    assert "timed out after 1s" in result.stderr
    assert elapsed < 5
    survivors = [cmd for cmd in _guest_cmdlines(sandbox) if cmd.startswith("sleep 30")]
    assert survivors == []
    assert sandbox.exec("echo alive").stdout == "alive\n"

    # Both sides of a pipe (the Stage 1 bug: only /bin/sh was killed).
    result = sandbox.exec("sleep 31 | cat", timeout_s=1)
    assert result.exit_code == -1
    assert [cmd for cmd in _guest_cmdlines(sandbox) if cmd.startswith(("sleep 31", "cat"))] == []


def test_snapshot_keeps_processes_and_memory(make_vm):
    sandbox = make_vm("snap")
    assert sandbox.ensure_running().kind == "created"
    boot_id = sandbox.exec("cat /proc/sys/kernel/random/boot_id").stdout
    # A background process holding state only in memory (it never writes it to disk).
    sandbox.exec(
        "python3 -c \"import os, time; open('/tmp/bg.pid', 'w').write(str(os.getpid())); time.sleep(10**6)\" "
        ">/dev/null 2>&1 &"
    )
    time.sleep(0.5)
    pid = sandbox.exec("cat /tmp/bg.pid").stdout.strip()
    assert pid

    sandbox.hibernate("snapshot")
    assert sandbox.status() == "snapshotted"
    stats = sandbox.stats()
    assert stats["pid"] is None and stats["rss_bytes"] is None  # no process, no RAM in use
    assert stats["snapshot_mem_bytes"] == 1024**3
    assert stats["snapshot_mem_allocated_bytes"] < 512 * 1024**2  # zero pages are holes

    time.sleep(2)
    wake = sandbox.ensure_running()
    assert wake.kind == "restored"
    assert sandbox.exec("cat /proc/sys/kernel/random/boot_id").stdout == boot_id  # not rebooted
    assert sandbox.exec(f"test -d /proc/{pid} && echo alive").stdout == "alive\n"
    # The guest clock is reset on wake, so it doesn't lag by the time spent hibernated.
    guest_now = float(sandbox.exec("date +%s.%N").stdout)
    assert abs(guest_now - time.time()) < 1.0
    assert sandbox.stats()["snapshot_mem_bytes"] == 0  # the snapshot is consumed by the restore


def test_writes_survive_a_crash_after_restore(make_vm):
    """If Firecracker dies, the VM cold-boots from its disk: nothing written before that may be lost."""
    sandbox = make_vm("crash")
    sandbox.ensure_running()
    sandbox.write_file("before.txt", "before")
    assert sandbox.exec("echo by-shell > shell.txt").exit_code == 0
    sandbox.hibernate("snapshot")
    assert sandbox.ensure_running().kind == "restored"
    sandbox.write_file("after.txt", "after")
    assert sandbox.exec("echo again >> shell.txt").exit_code == 0

    assert sandbox._call("crash", timeout=30)["state"] == "stopped"
    assert sandbox.ensure_running().kind == "booted"
    assert sandbox.read_file("before.txt") == "before"
    assert sandbox.read_file("after.txt") == "after"
    assert sandbox.read_file("shell.txt") == "by-shell\nagain\n"


def test_restored_vm_runs_at_full_speed(make_vm):
    """A restored VM must not be stuck on slow 4 KiB file-backed pages (see UffdLoader in fcd.py)."""
    sandbox = make_vm("speed")
    sandbox.ensure_running()
    sandbox.hibernate("snapshot")
    assert sandbox.ensure_running().kind == "restored"
    out = sandbox.exec(
        "python3 -c 'import subprocess, time\n"
        "t = time.perf_counter()\n"
        "for _ in range(20): subprocess.run([\"true\"])\n"
        "print((time.perf_counter() - t) / 20 * 1000)'"
    )
    spawn_ms = float(out.stdout)
    # About 1 ms with the uffd loader and huge pages, about 9 ms with the File backend.
    assert spawn_ms < 4, f"process spawn takes {spawn_ms:.1f} ms after restore"


def test_lifecycle_wake_kinds(make_vm):
    sandbox = make_vm("life")
    assert sandbox.status() is None
    assert sandbox.ensure_running().kind == "created"
    assert sandbox.ensure_running().kind == "already_running"

    sandbox.hibernate("pause")
    assert sandbox.status() == "paused"
    assert sandbox.ensure_running().kind == "unpaused"

    sandbox.hibernate("none")
    assert sandbox.ensure_running().kind == "already_running"

    sandbox.write_file("keep.txt", "kept")
    sandbox.hibernate("stop")  # the shared default; for Firecracker it means a snapshot
    assert sandbox.status() == "snapshotted"
    assert sandbox.ensure_running().kind == "restored"
    assert sandbox.read_file("keep.txt") == "kept"

    sandbox.hibernate("snapshot")
    sandbox.hibernate("snapshot")  # already asleep: a no-op
    assert sandbox.ensure_running().kind == "restored"

    with pytest.raises(ValueError):
        sandbox.hibernate("freeze")
    sandbox.remove()
    assert sandbox.status() is None


def test_file_tools(make_vm):
    sandbox = make_vm("files")
    sandbox.ensure_running()

    sandbox.write_file("dir/f.txt", "hello world\n")
    assert sandbox.exec("cat dir/f.txt").stdout == "hello world\n"
    assert sandbox.edit_file("dir/f.txt", "world", "there") == "edited dir/f.txt: replaced 1 occurrence"
    assert sandbox.read_file("dir/f.txt") == "hello there\n"
    with pytest.raises(EditError, match="not found"):
        sandbox.edit_file("dir/f.txt", "nope", "x")
    sandbox.write_file("twice.txt", "a a")
    with pytest.raises(EditError, match="2 times"):
        sandbox.edit_file("twice.txt", "a", "b")
    with pytest.raises(FileNotFoundError):
        sandbox.read_file("missing.txt")
    with pytest.raises(IsADirectoryError):
        sandbox.read_file("dir")

    with pytest.raises(PathOutsideSandboxError):
        sandbox.read_file("../etc/passwd")
    with pytest.raises(PathOutsideSandboxError):
        sandbox.write_file("../../x.txt", "x")
    assert sandbox.exec("ln -s /etc/passwd pw").exit_code == 0
    with pytest.raises(PathOutsideSandboxError):
        sandbox.read_file("pw")
    # Unicode survives the JSON round trip in both directions.
    sandbox.write_file("u.txt", "héllo ✓\n")
    assert sandbox.exec("cat u.txt").stdout == "héllo ✓\n"


def test_gnu_sed_in_place_and_probe(make_vm):
    sandbox = make_vm("sed")
    assert sandbox.ensure_running().kind == "created"
    sandbox.write_file("f", "a\n")
    result = sandbox.exec("sed -i 's/a/b/' f")
    assert result.exit_code == 0, result.stderr
    assert sandbox.read_file("f") == "b\n"

    block = sandbox.environment()
    assert "- OS: Debian GNU/Linux" in block
    assert "- sed: GNU" in block
    assert "- Python: 3.12" in block
    assert "- Network: off" in block
    assert "- Working directory: /workspace" in block
    assert sandbox._probe_file.exists()
    again = FirecrackerSandbox(sandbox.conversation_id, probe_dir=sandbox._probe_file.parent)
    assert again.environment() == block


def test_worker_wakes_and_snapshots_conversation_vm(tmp_path):
    with db.connect(config.TEST_DATABASE_URL) as conn:
        db.apply_schema(conn)
        conn.execute("TRUNCATE llm_calls, action_log, messages, events RESTART IDENTITY CASCADE")
        conversation_id = f"test-{uuid.uuid4().hex[:8]}-worker"
        sandboxes: list[FirecrackerSandbox] = []

        def factory(cid: str) -> FirecrackerSandbox:
            sandboxes.append(FirecrackerSandbox(cid, probe_dir=tmp_path / "probe"))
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
            assert sandboxes[0].status() == "snapshotted"
            action = conn.execute("SELECT status, result FROM action_log").fetchone()
            assert action["status"] == "done" and "sandbox" in action["result"]
            assert llm.systems[0].startswith("Environment:\n- OS: Debian GNU/Linux")

            second = db.enqueue(conn, conversation_id, "again")
            llm2 = FakeLLM(
                [
                    make_response(bash_call("toolu_2", "cat out.txt"), stop_reason="tool_use"),
                    make_response(TextBlock(type="text", text="ok"), stop_reason="end_turn"),
                ]
            )
            process_one(conn, factory, llm2, runs_dir=tmp_path, hibernate_mode=None)
            row = conn.execute("SELECT * FROM events WHERE id = %s", (second,)).fetchone()
            assert row["status"] == "done"
            assert row["sandbox_wake_kind"] == "restored"
            results = conn.execute("SELECT result FROM action_log WHERE event_id = %s", (second,)).fetchall()
            assert "hi" in results[0]["result"]
            assert sandboxes[1].status() == "snapshotted"  # SANDBOX_HIBERNATE default "stop" = snapshot
        finally:
            sandboxes[0].remove()


def test_client_sends_no_environment(tmp_path, monkeypatch):
    """The worker's environment (API keys) never goes over the wire: requests carry only the command or file."""
    import json
    import socketserver
    import threading

    for name in list(os.environ):
        if any(word in name.upper() for word in ("KEY", "TOKEN", "SECRET")):
            monkeypatch.delenv(name)  # so a failure here can't involve real keys
    marker = f"should-not-leak-{uuid.uuid4().hex}"
    monkeypatch.setenv("FAKE_PROVIDER_API_KEY", marker)
    requests: list[bytes] = []

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            line = self.rfile.readline()
            requests.append(line)
            op = json.loads(line)["op"]
            reply = {"exec": {"exit_code": 0, "stdout": "", "stderr": "", "duration_ms": 1, "timed_out": False},
                     "read": {"content": "x"}}.get(op, {})
            self.wfile.write(json.dumps({"ok": True, **reply}).encode() + b"\n")

    with socketserver.TCPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        token = tmp_path / "token"
        token.write_text("t")
        sandbox = FirecrackerSandbox("c", address=f"127.0.0.1:{server.server_address[1]}", token_file=token)
        sandbox.exec("env")
        sandbox.write_file("f", "x")
        sandbox.edit_file("f", "x", "y")
        server.shutdown()

    leaked = any(marker.encode() in raw for raw in requests)
    fields = sorted({key for raw in requests for key in json.loads(raw)})
    assert not leaked
    assert fields == ["cmd", "content", "conversation", "op", "path", "timeout_s", "token"]


def test_daemon_rejects_bad_token(tmp_path):
    bad = tmp_path / "token"
    bad.write_text("not-the-token")
    with pytest.raises(PermissionError):
        FirecrackerSandbox("whoever", token_file=bad).status()
