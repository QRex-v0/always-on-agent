"""Guest agent: runs inside each Firecracker microVM and serves the host over vsock.

PID 1 forks the server and then only reaps processes, so commands that leave
orphans behind (`sleep 30 &`) never turn into zombies. Requests and responses
are JSON lines. Python standard library only: the rootfs is the stock
python:3.12-slim image plus this file.
"""

import json
import os
import signal
import socket
import subprocess
import threading
import time

VSOCK_PORT = 52
WORKDIR = "/workspace"
CGROUP_ROOT = "/sys/fs/cgroup"
CMDS_CGROUP = f"{CGROUP_ROOT}/cmds"
AGENT_CGROUP = f"{CGROUP_ROOT}/agent"
PIDS_MAX = 256
# The whole environment of every command. Nothing comes from the host or from PID 1.
COMMAND_ENV = {
    "PATH": "/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
    "HOME": WORKDIR,
}
# Joins the per-command cgroup before running the command, so the timeout can kill
# everything it starts, including processes that escape its process group with setsid.
_WRAPPER = 'echo $$ > "$1/cgroup.procs" && echo 0 > /proc/self/oom_score_adj && exec /bin/sh -c "$2"'
_exec_ids = iter(range(1, 1 << 62))
_exec_ids_lock = threading.Lock()


class RequestError(Exception):
    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def _write(path: str, value: str) -> None:
    with open(path, "w") as f:
        f.write(value)


def setup_cgroups() -> None:
    _write(f"{CGROUP_ROOT}/cgroup.subtree_control", "+pids +memory")
    for path in (AGENT_CGROUP, CMDS_CGROUP):
        os.makedirs(path, exist_ok=True)
    _write(f"{AGENT_CGROUP}/cgroup.procs", str(os.getpid()))
    _write(f"{CMDS_CGROUP}/cgroup.subtree_control", "+pids +memory")
    _write(f"{CMDS_CGROUP}/pids.max", str(PIDS_MAX))


def kill_cgroup(path: str) -> None:
    try:
        _write(f"{path}/cgroup.kill", "1")
    except FileNotFoundError:
        return
    # cgroup.kill is asynchronous; wait until the group is empty.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with open(f"{path}/cgroup.procs") as f:
            if not f.read().strip():
                return
        time.sleep(0.005)


def remove_empty_cgroups() -> None:
    for name in os.listdir(CMDS_CGROUP):
        if name.startswith("exec-"):
            try:
                os.rmdir(f"{CMDS_CGROUP}/{name}")
            except OSError:
                pass  # still has processes (a background job the command left running)


def op_exec(req: dict) -> dict:
    cmd = req["cmd"]
    timeout_s = float(req.get("timeout_s", 60))
    with _exec_ids_lock:
        exec_id = next(_exec_ids)
    cgroup = f"{CMDS_CGROUP}/exec-{exec_id}"
    os.makedirs(cgroup)
    start = time.perf_counter()
    proc = subprocess.Popen(
        ["/bin/sh", "-c", _WRAPPER, "aoa-exec", cgroup, cmd],
        cwd=WORKDIR,
        env=COMMAND_ENV,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_cgroup(cgroup)
        stdout, stderr = proc.communicate()
    # Flush the guest page cache to the data disk, so the command's writes survive a crash of
    # the VM (a host-side container writes the host's page cache; this is the equivalent).
    os.sync()
    duration_ms = round((time.perf_counter() - start) * 1000)
    remove_empty_cgroups()
    return {
        "exit_code": -1 if timed_out else proc.returncode,
        "stdout": stdout.decode("utf-8", errors="replace"),
        "stderr": stderr.decode("utf-8", errors="replace"),
        "duration_ms": duration_ms,
        "timed_out": timed_out,
    }


def confined(path: str) -> str:
    candidate = os.path.realpath(os.path.join(WORKDIR, path))
    if os.path.commonpath([candidate, WORKDIR]) != WORKDIR:
        raise RequestError("PathOutsideSandboxError", f"path escapes sandbox root: {path}")
    return candidate


def op_read(req: dict) -> dict:
    with open(confined(req["path"]), encoding="utf-8") as f:
        return {"content": f.read()}


def op_write(req: dict) -> dict:
    target = confined(req["path"])
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8") as f:
        f.write(req["content"])
    os.sync()
    return {}


def op_set_time(req: dict) -> dict:
    # After a snapshot restore the guest clock still shows the time the snapshot was taken.
    before = time.time_ns()
    time.clock_settime_ns(time.CLOCK_REALTIME, int(req["epoch_ns"]))
    return {"skew_ms": round((int(req["epoch_ns"]) - before) / 1e6)}


def op_sync(req: dict) -> dict:
    os.sync()
    return {}


def op_ping(req: dict) -> dict:
    return {"pong": True}


OPS = {"exec": op_exec, "read": op_read, "write": op_write, "set_time": op_set_time, "sync": op_sync, "ping": op_ping}


def handle(conn: socket.socket) -> None:
    with conn, conn.makefile("rb") as reader:
        for line in reader:
            try:
                req = json.loads(line)
                resp = {"ok": True, **OPS[req["op"]](req)}
            except RequestError as exc:
                resp = {"ok": False, "error": exc.kind, "message": str(exc)}
            except (OSError, UnicodeDecodeError, KeyError, ValueError) as exc:
                resp = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
            conn.sendall(json.dumps(resp).encode() + b"\n")


def serve() -> None:
    setup_cgroups()
    _write("/proc/self/oom_score_adj", "-1000")
    sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    sock.bind((socket.VMADDR_CID_ANY, VSOCK_PORT))
    sock.listen(16)
    while True:
        conn, _ = sock.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


def setup_system() -> None:
    # The image has no iproute2, so bring up loopback with an ioctl. lo is the only interface.
    import fcntl
    import struct

    SIOCGIFFLAGS, SIOCSIFFLAGS, IFF_UP = 0x8913, 0x8914, 0x1
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        ifreq = fcntl.ioctl(s, SIOCGIFFLAGS, struct.pack("16sh14x", b"lo", 0))
        flags = struct.unpack("16sh14x", ifreq)[1]
        fcntl.ioctl(s, SIOCSIFFLAGS, struct.pack("16sh14x", b"lo", flags | IFF_UP))
    socket.sethostname("sandbox")
    _write("/proc/self/oom_score_adj", "-1000")


def main() -> None:
    setup_system()
    while True:
        server = os.fork()
        if server == 0:
            try:
                serve()
            finally:
                os._exit(1)
        while True:
            try:
                pid, _ = os.wait()
            except ChildProcessError:
                break
            if pid == server:
                break  # the server died; start a new one
        time.sleep(0.1)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    main()
