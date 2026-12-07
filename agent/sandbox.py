"""Sandboxes: where the agent runs commands and reads or writes files."""

import errno
import hashlib
import os
import platform
import re
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, Protocol

from agent import config
from agent.config import PROJECT_ROOT

DEFAULT_ROOT = PROJECT_ROOT / "workspace"
DEFAULT_WORKSPACES_DIR = PROJECT_ROOT / "data" / "workspaces"
CONTAINER_WORKDIR = "/workspace"

# The only environment variables passed to commands. Everything else (including
# the API keys config.py loads from .env) stays out of reach of the model.
_ALLOWED_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR")


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int


class Sandbox(Protocol):
    def exec(self, cmd: str, timeout_s: int = 60) -> ExecResult: ...

    def read_file(self, path: str) -> str: ...

    def write_file(self, path: str, content: str) -> None: ...

    def edit_file(self, path: str, old: str, new: str) -> str: ...

    def environment(self) -> str:
        """A short description of where commands run, for the system prompt."""
        ...


class PathOutsideSandboxError(ValueError):
    """A file path resolved to a location outside the sandbox root."""


class LocalSandbox:
    """Runs commands on this machine with the working directory set to `root`.

    File paths are confined to `root`. Shell commands are NOT isolated: they can
    reach anything your user account can, so approval is the real safeguard.
    """

    def __init__(
        self,
        root: Path = DEFAULT_ROOT,
        require_approval: bool = True,
        input_fn: Callable[[str], str] = input,
    ) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.require_approval = require_approval
        self._input = input_fn
        self._environment: str | None = None

    def exec(self, cmd: str, timeout_s: int = 60) -> ExecResult:
        if self.require_approval and not self._approve(cmd):
            return ExecResult(exit_code=-1, stdout="", stderr="denied by user", duration_ms=0)

        start = time.perf_counter()
        # A new session makes the shell the leader of its own process group, so a
        # timeout can kill the shell and every child it spawned (e.g. both sides of
        # `sleep 100 | cat`), not just /bin/sh.
        proc = subprocess.Popen(
            cmd,
            shell=True,
            cwd=self.root,
            env=_scrubbed_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc.pid)
            stdout, _ = proc.communicate()
            return ExecResult(
                exit_code=-1,
                stdout=stdout,
                stderr=f"timed out after {timeout_s}s",
                duration_ms=_ms_since(start),
            )
        except BaseException:
            # The group is outside our session, so Ctrl-C never reaches it.
            _kill_process_group(proc.pid)
            proc.wait()
            raise
        return ExecResult(proc.returncode, stdout, stderr, _ms_since(start))

    def read_file(self, path: str) -> str:
        return _confined(self.root, path).read_text(encoding="utf-8")

    def write_file(self, path: str, content: str) -> None:
        target = _confined(self.root, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def edit_file(self, path: str, old: str, new: str) -> str:
        return _edit_confined(self.root, path, old, new)

    def environment(self) -> str:
        if self._environment is None:
            self._environment = format_environment(_host_environment(self.root))
        return self._environment

    def _approve(self, cmd: str) -> bool:
        print(f"\n[approval] command to run in {self.root}:\n  $ {cmd}")
        try:
            answer = self._input("Run it? [y/N] ")
        except EOFError:
            return False
        return answer.strip().lower() in {"y", "yes"}


def _confined(root: Path, path: str) -> Path:
    # resolve() follows symlinks and "..", so this also catches links that point out.
    candidate = (root / path).resolve()
    if not candidate.is_relative_to(root):
        raise PathOutsideSandboxError(f"path escapes sandbox root: {path}")
    return candidate


class EditError(ValueError):
    """edit_file could not make exactly one replacement."""


def _edit_confined(root: Path, path: str, old: str, new: str) -> str:
    if not old:
        raise EditError("old text must not be empty; use write_file to create a file")
    target = _confined(root, path)
    updated, message = apply_edit(target.read_text(encoding="utf-8"), path, old, new)
    target.write_text(updated, encoding="utf-8")
    return message


def apply_edit(text: str, path: str, old: str, new: str) -> tuple[str, str]:
    """Replace exactly one occurrence of `old` in `text`. Returns (new text, message for the model)."""
    if not old:
        raise EditError("old text must not be empty; use write_file to create a file")
    count = text.count(old)
    if count == 0:
        raise EditError(f"old text not found in {path}; read the file and copy the text exactly, including whitespace")
    if count > 1:
        raise EditError(
            f"old text found {count} times in {path}; include more surrounding context so it matches exactly once"
        )
    return text.replace(old, new, 1), f"edited {path}: replaced 1 occurrence"


# Environment probe: what the model needs to know to pick working commands.
PROBE_COMMAND = (
    "cat /etc/os-release; uname -m; python3 --version; sed --version | head -1; which git curl node 2>/dev/null"
)
PROBED_TOOLS = ("git", "curl", "node")
_KNOWN_ARCHES = {"x86_64", "amd64", "aarch64", "arm64", "armv7l", "i686", "riscv64", "ppc64le", "s390x"}


@dataclass(frozen=True)
class EnvironmentInfo:
    os: str
    arch: str
    python: str  # version, or "" if python3 is missing
    sed: str  # "GNU", "BSD", or "" if sed is missing
    tools: tuple[str, ...]  # the PROBED_TOOLS found on PATH
    network: bool
    cwd: str


def parse_probe(output: str) -> dict[str, object]:
    """Pull OS, arch, Python version, sed flavor, and tools out of PROBE_COMMAND's output."""
    os_name = arch = python = sed = ""
    tools = []
    for raw in output.splitlines():
        line = raw.strip()
        if line.startswith("PRETTY_NAME="):
            os_name = line.split("=", 1)[1].strip().strip('"')
        elif line in _KNOWN_ARCHES:
            arch = line
        elif line.startswith("Python "):
            python = line.split()[1]
        elif "sed" in line and "GNU" in line:
            sed = "GNU"
        elif line.startswith("/") and Path(line).name in PROBED_TOOLS:
            tools.append(Path(line).name)
    return {"os": os_name or "unknown Linux", "arch": arch or "unknown", "python": python, "sed": sed, "tools": tuple(tools)}


def format_environment(info: EnvironmentInfo) -> str:
    """The Environment block at the start of the system prompt. Keep it short and stable."""
    sed = {
        "GNU": "GNU (sed -i 's/a/b/' f edits in place)",
        "BSD": "BSD (in-place edits need sed -i '' 's/a/b/' f)",
    }.get(info.sed, "not installed")
    missing = [tool for tool in PROBED_TOOLS if tool not in info.tools]
    tools = ", ".join(info.tools) or "none"
    if missing:
        tools += f" (not installed: {', '.join(missing)})"
    return "\n".join(
        [
            "Environment:",
            f"- OS: {info.os}, {info.arch}",
            f"- Python: {info.python or 'not installed'}",
            f"- sed: {sed}",
            f"- Tools: {tools}",
            f"- Network: {'on' if info.network else 'off (no internet access)'}",
            f"- Working directory: {info.cwd} (file tool paths are relative to it)",
        ]
    )


def _host_environment(root: Path) -> EnvironmentInfo:
    env = _scrubbed_env()
    search_path = env.get("PATH")

    def run(*argv: str) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(argv, capture_output=True, text=True, env=env, cwd=root, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return None

    system = platform.system()
    if system == "Darwin":
        os_name = f"macOS {platform.mac_ver()[0]}".strip()
    elif system == "Linux":
        try:
            os_name = platform.freedesktop_os_release().get("PRETTY_NAME", "Linux")
        except OSError:
            os_name = f"Linux {platform.release()}"
    else:
        os_name = f"{system} {platform.release()}".strip()

    python_proc = run("python3", "--version")
    python = ""
    if python_proc and python_proc.returncode == 0:
        python = (python_proc.stdout or python_proc.stderr).split()[-1]

    sed = ""
    if shutil.which("sed", path=search_path):
        sed_proc = run("sed", "--version")
        sed = "GNU" if sed_proc and sed_proc.returncode == 0 and "GNU" in sed_proc.stdout else "BSD"

    return EnvironmentInfo(
        os=os_name,
        arch=platform.machine(),
        python=python,
        sed=sed,
        tools=tuple(t for t in PROBED_TOOLS if shutil.which(t, path=search_path)),
        network=True,
        cwd=str(root),
    )


def _scrubbed_env() -> dict[str, str]:
    return {name: os.environ[name] for name in _ALLOWED_ENV if name in os.environ}


def _kill_process_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # every process in the group already exited


def _ms_since(start: float) -> int:
    return round((time.perf_counter() - start) * 1000)


class WakeResult(NamedTuple):
    wake_ms: int
    kind: str  # 'created' | 'started' | 'unpaused' | 'already_running'


HIBERNATE_MODES = ("stop", "pause", "none")
# Name and directory characters accepted unchanged; anything else is replaced.
_SAFE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")
# Environment for commands inside the container. `env -i` drops everything the
# image sets (python images ship GPG_KEY, for example), so this is the whole env.
_CONTAINER_ENV = ("PATH=/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG=C.UTF-8", "HOME=/workspace")
_HOST_TIMEOUT_GRACE_S = 5
_DOCKER_CMD_TIMEOUT_S = 120  # create/start/stop; a first `docker run` may pull the image
# How often the workspace size is checked while a command runs, and between commands.
_DISK_POLL_S = 0.05
_DISK_IDLE_POLL_S = 0.25
# Kills every process in the container except init (PID 1) and `sleep infinity`, the
# lowest other PID because the container started it first; the container keeps running.
_KILL_COMMANDS = (
    'keeper=""; for p in $(ls /proc | grep -E "^[0-9]+$" | sort -n); do '
    '[ "$p" = 1 ] && continue; [ -z "$keeper" ] && keeper=$p && continue; '
    '[ "$p" = $$ ] || kill -KILL "$p" 2>/dev/null; done; true'
)


def sanitize_conversation_id(conversation_id: str) -> str:
    """Map a conversation ID to a string safe for a container name and a directory name.

    Safe IDs pass through unchanged. Others are rewritten and get a hash suffix, so
    two IDs that rewrite to the same text (`a/b`, `a:b`) still map to different names.
    """
    if _SAFE_ID.fullmatch(conversation_id) and conversation_id not in (".", ".."):
        return conversation_id
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]", "-", conversation_id).strip(".-")[:40] or "conversation"
    digest = hashlib.sha256(conversation_id.encode()).hexdigest()[:10]
    return f"{cleaned}-{digest}"


class DockerSandbox:
    """One long-lived container per conversation, with the conversation's workspace bind-mounted at /workspace.

    The container is the safety boundary: no network (by default), resource limits,
    and no host environment, so commands run without an approval prompt.
    """

    def __init__(
        self,
        conversation_id: str,
        *,
        image: str | None = None,
        network: str | None = None,
        workspaces_dir: Path = DEFAULT_WORKSPACES_DIR,
    ) -> None:
        self.conversation_id = conversation_id
        slug = sanitize_conversation_id(conversation_id)
        self.name = f"aoa-{slug}"
        self.image = image or config.SANDBOX_IMAGE
        self.network = network or config.SANDBOX_NETWORK
        self.root = (Path(workspaces_dir) / slug).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        # Outside the workspace, so commands in the container can't read or change it.
        self._probe_file = Path(workspaces_dir).resolve().parent / "sandbox_env" / f"{slug}.txt"
        self._probe_output: str | None = None
        self.disk_limit_bytes = config.SANDBOX_WORKSPACE_MB * 2**20
        self._watcher: threading.Thread | None = None
        self._watch_stop = threading.Event()
        self._executing = False
        self._disk_kills = 0
        self._disk_over = 0

    def exec(self, cmd: str, timeout_s: int = 60) -> ExecResult:
        used = _disk_usage(self.root)
        argv = [
            "docker", "exec", "-w", CONTAINER_WORKDIR, self.name,
            "env", "-i", *_CONTAINER_ENV,
            # No single file may grow past the room left in the workspace (ulimit -f counts
            # 512-byte blocks), and once it is over the limit nothing can grow, while rm
            # still works. Many files growing at once are caught by _watch_disk.
            "sh", "-c", 'ulimit -f "$1" && exec timeout -s KILL "$2" sh -c "$3"', "aoa-exec",
            str(max(0, self.disk_limit_bytes - used) // 512),
            # Killing the host-side `docker exec` client leaves the process running in
            # the container, so the limit is enforced in there. Without --foreground,
            # timeout signals its whole process group, which catches `sleep 30 &` too.
            str(timeout_s),
            cmd,
        ]
        self._start_disk_watch()
        kills_before = self._disk_kills
        self._executing = True
        start = time.perf_counter()
        try:
            proc = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s + _HOST_TIMEOUT_GRACE_S,
            )
        except subprocess.TimeoutExpired as exc:
            return ExecResult(
                exit_code=-1,
                stdout=_as_text(exc.stdout),
                stderr=f"timed out after {timeout_s}s (docker exec did not return)",
                duration_ms=_ms_since(start),
            )
        finally:
            self._executing = False
        duration_ms = _ms_since(start)
        stderr = proc.stderr
        if self._disk_kills != kills_before:
            note = (f"killed: the workspace went over its {self.disk_limit_bytes // 2**20} MiB disk limit "
                    f"({self._disk_over // 2**20} MiB used); delete files to free space")
            return ExecResult(proc.returncode, proc.stdout, (stderr + "\n" + note).lstrip(), duration_ms)
        if proc.returncode == 128 + signal.SIGKILL and duration_ms >= timeout_s * 1000:
            return ExecResult(-1, proc.stdout, (stderr + f"\ntimed out after {timeout_s}s").lstrip(), duration_ms)
        return ExecResult(proc.returncode, proc.stdout, stderr, duration_ms)

    def _start_disk_watch(self) -> None:
        if self._watcher is not None and self._watcher.is_alive():
            return
        self._watch_stop = threading.Event()
        self._watcher = threading.Thread(
            target=self._watch_disk, args=(self._watch_stop,), name=f"disk-{self.name}", daemon=True
        )
        self._watcher.start()

    def _stop_disk_watch(self) -> None:
        if self._watcher is not None:
            self._watch_stop.set()
            self._watcher.join()
            self._watcher = None

    def _watch_disk(self, stop: threading.Event) -> None:
        """While the sandbox is awake, kill its processes when the workspace grows past the limit.

        It runs between commands too, because a background process (`setsid cmd &`) keeps
        writing after its command returns. Over the limit, only growth triggers a kill, so
        commands that delete files still run. Each walk is spaced by at least 4x its own
        duration, so a large workspace costs at most a quarter of a CPU.
        """
        previous = _disk_usage(self.root)
        wait_s = _DISK_POLL_S
        while not stop.wait(wait_s):
            started = time.perf_counter()
            used = _disk_usage(self.root)
            if used > self.disk_limit_bytes and used > previous:
                self._disk_over = used
                self._disk_kills += 1
                _docker("exec", self.name, "sh", "-c", _KILL_COMMANDS, check=False)
                used = _disk_usage(self.root)
            previous = used
            poll = _DISK_POLL_S if self._executing else _DISK_IDLE_POLL_S
            wait_s = max(poll, 4 * (time.perf_counter() - started))

    def _check_room(self, path: str, growth: int) -> None:
        used = _disk_usage(self.root)
        try:
            existing = os.lstat(self.root / path).st_blocks * 512 if path else 0
        except OSError:
            existing = 0
        if used - existing + growth > self.disk_limit_bytes:
            raise OSError(
                errno.ENOSPC,
                f"the workspace disk limit is {self.disk_limit_bytes // 2**20} MiB "
                f"({used // 2**20} MiB used); delete files to free space",
            )

    def read_file(self, path: str) -> str:
        return _confined(self.root, path).read_text(encoding="utf-8")

    def write_file(self, path: str, content: str) -> None:
        self._check_room(path, len(content.encode()))
        target = _confined(self.root, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def edit_file(self, path: str, old: str, new: str) -> str:
        self._check_room("", max(0, len(new.encode()) - len(old.encode())))
        return _edit_confined(self.root, path, old, new)

    def environment(self) -> str:
        """Summary of the container, from the probe run when it was created."""
        if self._probe_output is None and self._probe_file.exists():
            self._probe_output = self._probe_file.read_text(encoding="utf-8")
        if self._probe_output is None and self.status() == "running":
            self._probe()
        facts = parse_probe(self._probe_output or "")
        return format_environment(
            EnvironmentInfo(**facts, network=self.network != "none", cwd=CONTAINER_WORKDIR)  # type: ignore[arg-type]
        )

    def status(self) -> str | None:
        """Docker's container state ('running', 'paused', 'exited', ...), or None if it doesn't exist."""
        proc = _docker("container", "inspect", "--format", "{{.State.Status}}", self.name, check=False)
        if proc.returncode != 0:
            if "no such container" in proc.stderr.lower():
                return None
            raise DockerError(f"docker inspect {self.name} failed: {proc.stderr.strip()}")
        return proc.stdout.strip()

    def ensure_running(self) -> WakeResult:
        start = time.perf_counter()
        state = self.status()
        if state is None:
            self._create()
            kind = "created"
        elif state == "running":
            kind = "already_running"
        elif state == "paused":
            _docker("unpause", self.name)
            kind = "unpaused"
        else:  # created, exited, dead
            _docker("start", self.name)
            kind = "started"
        self._start_disk_watch()
        return WakeResult(_ms_since(start), kind)

    def hibernate(self, mode: str | None = None) -> None:
        mode = mode or config.SANDBOX_HIBERNATE
        if mode not in HIBERNATE_MODES:
            raise ValueError(f"unknown hibernate mode {mode!r}; expected one of {HIBERNATE_MODES}")
        # The turn is over. With "none", processes left running are no longer watched.
        self._stop_disk_watch()
        if mode == "none":
            return
        state = self.status()
        if mode == "pause" and state == "running":
            _docker("pause", self.name)
        elif mode == "stop" and state in ("running", "paused"):
            # --init makes tini PID 1, so SIGTERM ends `sleep infinity` without the grace wait.
            _docker("stop", "--time", "2", self.name)

    def remove(self) -> None:
        """Delete the container (the workspace directory on the host is kept)."""
        self._stop_disk_watch()
        _docker("rm", "--force", self.name, check=False)
        self._probe_file.unlink(missing_ok=True)
        self._probe_output = None

    def remove_stopped(self) -> bool:
        """Remove a stopped container without forcing it or deleting its workspace."""
        if self.status() is not None:
            proc = _docker("rm", self.name, check=False)
            if proc.returncode != 0 and "no such container" not in proc.stderr.lower():
                return False
        self._probe_file.unlink(missing_ok=True)
        self._probe_output = None
        return True

    def _create(self) -> None:
        _docker(
            "run", "--detach", "--init",
            "--name", self.name,
            "--label", "always-on-agent.conversation",
            "--network", self.network,
            "--memory", "1g",
            "--cpus", "1",
            "--pids-limit", "256",
            "--volume", f"{self.root}:{CONTAINER_WORKDIR}",
            "--workdir", CONTAINER_WORKDIR,
            self.image,
            "sleep", "infinity",
        )
        self._probe()

    def _probe(self) -> None:
        # `which` exits 1 when a tool is missing, so only the output matters.
        self._probe_output = self.exec(PROBE_COMMAND, timeout_s=20).stdout
        self._probe_file.parent.mkdir(parents=True, exist_ok=True)
        self._probe_file.write_text(self._probe_output, encoding="utf-8")


class DockerError(RuntimeError):
    pass


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["docker", *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=_DOCKER_CMD_TIMEOUT_S,
    )
    if check and proc.returncode != 0:
        raise DockerError(f"docker {args[0]} failed (exit {proc.returncode}): {proc.stderr.strip()}")
    return proc


def _disk_usage(root: Path) -> int:
    """Bytes allocated under root, counting each inode once and following no symlinks."""
    seen: set[tuple[int, int]] = set()
    total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError:
                continue  # deleted while walking
            if (st.st_dev, st.st_ino) not in seen:
                seen.add((st.st_dev, st.st_ino))
                total += st.st_blocks * 512
    return total


def _as_text(data: str | bytes | None) -> str:
    if data is None:
        return ""
    return data if isinstance(data, str) else data.decode("utf-8", errors="replace")
