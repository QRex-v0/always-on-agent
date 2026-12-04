"""Sandboxes: where the agent runs commands and reads or writes files."""

import os
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from agent.config import PROJECT_ROOT

DEFAULT_ROOT = PROJECT_ROOT / "workspace"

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
        return self._resolve(path).read_text(encoding="utf-8")

    def write_file(self, path: str, content: str) -> None:
        target = self._resolve(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def _resolve(self, path: str) -> Path:
        # resolve() follows symlinks and "..", so this also catches links that point out.
        candidate = (self.root / path).resolve()
        if not candidate.is_relative_to(self.root):
            raise PathOutsideSandboxError(f"path escapes sandbox root: {path}")
        return candidate

    def _approve(self, cmd: str) -> bool:
        print(f"\n[approval] command to run in {self.root}:\n  $ {cmd}")
        try:
            answer = self._input("Run it? [y/N] ")
        except EOFError:
            return False
        return answer.strip().lower() in {"y", "yes"}


def _scrubbed_env() -> dict[str, str]:
    return {name: os.environ[name] for name in _ALLOWED_ENV if name in os.environ}


def _kill_process_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # every process in the group already exited


def _ms_since(start: float) -> int:
    return round((time.perf_counter() - start) * 1000)
