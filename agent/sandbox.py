"""Sandboxes: where the agent runs commands and reads or writes files."""

import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from agent.config import PROJECT_ROOT

DEFAULT_ROOT = PROJECT_ROOT / "workspace"

# Substrings of environment variable names that are never passed to commands,
# so the model can't read keys (e.g. by running `env`) that config.py loaded.
_SECRET_ENV_MARKERS = ("API_KEY", "SECRET", "TOKEN", "PASSWORD")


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
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=self.root,
                env=_scrubbed_env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired as exc:
            return ExecResult(
                exit_code=-1,
                stdout=_to_text(exc.stdout),
                stderr=f"timed out after {timeout_s}s",
                duration_ms=_ms_since(start),
            )
        return ExecResult(proc.returncode, proc.stdout, proc.stderr, _ms_since(start))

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
    return {
        name: value
        for name, value in os.environ.items()
        if not any(marker in name.upper() for marker in _SECRET_ENV_MARKERS)
    }


def _to_text(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def _ms_since(start: float) -> int:
    return round((time.perf_counter() - start) * 1000)
