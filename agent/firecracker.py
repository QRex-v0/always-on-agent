"""FirecrackerSandbox: one Firecracker microVM per conversation.

The microVMs run inside a Lima VM (Firecracker needs /dev/kvm; on macOS that only
exists inside a Linux VM with nested virtualization). This class is a thin client
for the daemon there (firecracker/fcd.py), which Lima exposes on 127.0.0.1:7781.
Commands and file operations run inside the guest; nothing is shared with the Mac.

Hibernating writes a full memory snapshot and exits the VM; waking restores it, so
processes, page cache and /tmp come back exactly as they were. Set it up once with
`firecracker/setup.sh`.
"""

import json
import socket
import time
from pathlib import Path
from typing import Any

from agent import config
from agent.config import PROJECT_ROOT
from agent.sandbox import (
    CONTAINER_WORKDIR,
    PROBE_COMMAND,
    EnvironmentInfo,
    ExecResult,
    PathOutsideSandboxError,
    WakeResult,
    apply_edit,
    format_environment,
    parse_probe,
    sanitize_conversation_id,
)

DEFAULT_TOKEN_FILE = PROJECT_ROOT / "data" / "firecracker" / "token"
DEFAULT_PROBE_DIR = PROJECT_ROOT / "data" / "sandbox_env"
# Firecracker modes; "stop" (the shared SANDBOX_HIBERNATE default) means "free the memory", i.e. snapshot.
FIRECRACKER_HIBERNATE_MODES = ("snapshot", "stop", "pause", "none")
_LIFECYCLE_TIMEOUT_S = 120
_FILE_TIMEOUT_S = 40
_HOST_TIMEOUT_GRACE_S = 15

# Guest errors that map onto the exceptions the other sandboxes raise.
_ERRORS: dict[str, type[Exception]] = {
    "PathOutsideSandboxError": PathOutsideSandboxError,
    "FileNotFoundError": FileNotFoundError,
    "IsADirectoryError": IsADirectoryError,
    "NotADirectoryError": NotADirectoryError,
    "PermissionError": PermissionError,
    "UnicodeDecodeError": ValueError,
}


class FirecrackerError(RuntimeError):
    pass


class FirecrackerSandbox:
    def __init__(
        self,
        conversation_id: str,
        *,
        address: str | None = None,
        token_file: Path = DEFAULT_TOKEN_FILE,
        probe_dir: Path = DEFAULT_PROBE_DIR,
    ) -> None:
        self.conversation_id = conversation_id
        self.slug = sanitize_conversation_id(conversation_id)
        self.name = f"aoa-fc-{self.slug}"
        host, _, port = (address or config.FIRECRACKER_DAEMON).rpartition(":")
        self._address = (host or "127.0.0.1", int(port))
        self._token_file = Path(token_file)
        self._probe_file = Path(probe_dir) / f"firecracker-{self.slug}.txt"
        self._probe_output: str | None = None
        self.last_wake_phases: dict[str, int] = {}
        self.last_hibernate: dict[str, Any] = {}

    # ---- Sandbox protocol ----------------------------------------------------

    def exec(self, cmd: str, timeout_s: int = 60) -> ExecResult:
        start = time.perf_counter()
        resp = self._call("exec", timeout=timeout_s + _HOST_TIMEOUT_GRACE_S, cmd=cmd, timeout_s=timeout_s)
        duration_ms = round((time.perf_counter() - start) * 1000)
        stderr = resp["stderr"]
        if resp["timed_out"]:
            stderr = (stderr + f"\ntimed out after {timeout_s}s").lstrip()
        return ExecResult(resp["exit_code"], resp["stdout"], stderr, duration_ms)

    def read_file(self, path: str) -> str:
        return self._call("read", timeout=_FILE_TIMEOUT_S, path=path)["content"]

    def write_file(self, path: str, content: str) -> None:
        self._call("write", timeout=_FILE_TIMEOUT_S, path=path, content=content)

    def edit_file(self, path: str, old: str, new: str) -> str:
        updated, message = apply_edit(self.read_file(path) if old else "", path, old, new)
        self.write_file(path, updated)
        return message

    def environment(self) -> str:
        if self._probe_output is None and self._probe_file.exists():
            self._probe_output = self._probe_file.read_text(encoding="utf-8")
        if self._probe_output is None and self.status() == "running":
            self._probe()
        facts = parse_probe(self._probe_output or "")
        # The VM has no network device at all, so this is not configurable.
        return format_environment(EnvironmentInfo(**facts, network=False, cwd=CONTAINER_WORKDIR))  # type: ignore[arg-type]

    # ---- lifecycle -------------------------------------------------------------

    def status(self) -> str | None:
        """'running', 'paused', 'snapshotted', 'stopped' (disk only), or None if the VM doesn't exist."""
        return self._call("status", timeout=_FILE_TIMEOUT_S)["state"]

    def ensure_running(self) -> WakeResult:
        """Wake the VM. Kinds: created, restored (from a memory snapshot), unpaused, booted, already_running."""
        start = time.perf_counter()
        resp = self._call("ensure_running", timeout=_LIFECYCLE_TIMEOUT_S)
        self.last_wake_phases = resp["phases"]
        if resp["kind"] == "created":
            self._probe()  # counted in wake_ms, as in DockerSandbox
        return WakeResult(round((time.perf_counter() - start) * 1000), resp["kind"])

    def hibernate(self, mode: str | None = None) -> None:
        mode = mode or config.SANDBOX_HIBERNATE
        if mode not in FIRECRACKER_HIBERNATE_MODES:
            raise ValueError(f"unknown hibernate mode {mode!r}; expected one of {FIRECRACKER_HIBERNATE_MODES}")
        self.last_hibernate = self._call(
            "hibernate", timeout=_LIFECYCLE_TIMEOUT_S, mode="snapshot" if mode == "stop" else mode
        )

    def remove(self) -> None:
        """Delete the VM, its disk, and its snapshot."""
        self._call("remove", timeout=_LIFECYCLE_TIMEOUT_S)
        self._probe_file.unlink(missing_ok=True)
        self._probe_output = None

    def stats(self) -> dict[str, Any]:
        """Memory and disk use: rss_bytes while running, snapshot sizes while hibernated."""
        return self._call("stats", timeout=_FILE_TIMEOUT_S)

    def machine_config(self) -> dict[str, Any]:
        """Firecracker's view of the running VM (vCPUs, memory, drives, network interfaces)."""
        return self._call("machine_config", timeout=_FILE_TIMEOUT_S)

    # ---- internals ---------------------------------------------------------------

    def _probe(self) -> None:
        self._probe_output = self.exec(PROBE_COMMAND, timeout_s=20).stdout
        self._probe_file.parent.mkdir(parents=True, exist_ok=True)
        self._probe_file.write_text(self._probe_output, encoding="utf-8")

    def _call(self, op: str, *, timeout: float, **fields: Any) -> dict[str, Any]:
        request = {"token": self._token(), "op": op, "conversation": self.slug, **fields}
        try:
            with socket.create_connection(self._address, timeout=timeout) as sock:
                sock.sendall(json.dumps(request).encode() + b"\n")
                with sock.makefile("rb") as reader:
                    line = reader.readline()
        except OSError as exc:
            raise FirecrackerError(
                f"Firecracker daemon at {self._address[0]}:{self._address[1]} unreachable ({exc}); "
                "is the Lima VM running? Run firecracker/setup.sh"
            ) from exc
        if not line:
            raise FirecrackerError(f"Firecracker daemon closed the connection during {op}")
        resp = json.loads(line)
        if not resp.pop("ok"):
            raise _ERRORS.get(resp["error"], FirecrackerError)(resp["message"])
        return resp

    def _token(self) -> str:
        try:
            return self._token_file.read_text().strip()
        except FileNotFoundError:
            raise FirecrackerError(f"no daemon token at {self._token_file}; run firecracker/setup.sh") from None
