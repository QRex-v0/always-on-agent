import os
import platform
import subprocess
import sys
import threading
import time

import pytest

from agent.sandbox import (
    EditError,
    EnvironmentInfo,
    LocalSandbox,
    PathOutsideSandboxError,
    format_environment,
    parse_probe,
)


@pytest.fixture
def sandbox(tmp_path):
    return LocalSandbox(tmp_path / "ws", require_approval=False)


def test_files_inside_root_work(sandbox):
    sandbox.write_file("sub/a.txt", "hi")
    assert sandbox.read_file("sub/a.txt") == "hi"
    assert (sandbox.root / "sub" / "a.txt").read_text() == "hi"


@pytest.mark.parametrize("path", ["../secret.txt", "sub/../../secret.txt", "../../etc/passwd"])
def test_path_traversal_rejected(sandbox, tmp_path, path):
    (tmp_path / "secret.txt").write_text("top secret")

    with pytest.raises(PathOutsideSandboxError):
        sandbox.read_file(path)
    with pytest.raises(PathOutsideSandboxError):
        sandbox.write_file(path, "overwritten")
    assert (tmp_path / "secret.txt").read_text() == "top secret"


def test_absolute_path_outside_root_rejected(sandbox, tmp_path):
    outside = tmp_path / "outside.txt"
    with pytest.raises(PathOutsideSandboxError):
        sandbox.write_file(str(outside), "x")
    assert not outside.exists()


def test_symlink_escape_rejected(sandbox, tmp_path):
    (tmp_path / "secret.txt").write_text("top secret")
    (sandbox.root / "link").symlink_to(tmp_path)
    with pytest.raises(PathOutsideSandboxError):
        sandbox.read_file("link/secret.txt")


def test_symlinks_inside_root_are_followed(sandbox):
    sandbox.write_file("real/a.txt", "hi")
    (sandbox.root / "dirlink").symlink_to("real")
    (sandbox.root / "real" / "filelink").symlink_to("../real/a.txt")
    (sandbox.root / "abslink").symlink_to(sandbox.root / "real" / "a.txt")
    assert sandbox.read_file("dirlink/a.txt") == "hi"
    assert sandbox.read_file("real/filelink") == "hi"
    assert sandbox.read_file("abslink") == "hi"
    sandbox.write_file("dirlink/filelink", "changed")
    assert (sandbox.root / "real" / "a.txt").read_text() == "changed"
    assert (sandbox.root / "real" / "filelink").is_symlink()


# Code in a container can rename a directory and put a symlink in its place at any
# moment. This hook does that deterministically, at the moment the file tool opens the
# final file, i.e. after any path check has already passed.
_swap: dict | None = None


def _swap_on_open(event, args):
    global _swap
    if event != "open" or _swap is None or not isinstance(args[0], str):
        return
    if os.path.basename(args[0]) == _swap["trigger"]:
        swap, _swap = _swap, None
        os.rename(swap["dir"], swap["dir"] + ".real")
        os.symlink(swap["target"], swap["dir"])


sys.addaudithook(_swap_on_open)


@pytest.mark.parametrize("op", ["read", "write"])
def test_file_tools_ignore_a_symlink_swapped_in_after_the_check(sandbox, tmp_path, op):
    global _swap
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top secret")
    sandbox.write_file("x/secret.txt", "decoy")
    name = "secret.txt" if op == "read" else "new.txt"
    _swap = {"trigger": name, "dir": str(sandbox.root / "x"), "target": str(outside)}
    try:
        if op == "read":
            assert sandbox.read_file("x/secret.txt") == "decoy"
        else:
            sandbox.write_file("x/new.txt", "from the sandbox")
            assert not (outside / "new.txt").exists()
            assert (sandbox.root / "x.real" / "new.txt").read_text() == "from the sandbox"
    finally:
        _swap = None
    assert (sandbox.root / "x").is_symlink()  # the swap happened during the call


def test_read_file_rejects_a_fifo_without_blocking(sandbox):
    fifo = sandbox.root / "fifo"
    os.mkfifo(fifo)
    outcome: list[BaseException | str] = []

    def read():
        try:
            outcome.append(sandbox.read_file("fifo"))
        except Exception as exc:  # noqa: BLE001
            outcome.append(exc)

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    thread.join(3)
    if thread.is_alive():  # unblock the reader before failing
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
    assert not thread.is_alive(), "read_file blocked on a FIFO"
    assert isinstance(outcome[0], OSError)
    with pytest.raises(OSError):
        sandbox.write_file("fifo", "x")


def test_exec_runs_in_root(sandbox):
    result = sandbox.exec("pwd")
    assert result.exit_code == 0
    assert result.stdout.strip() == str(sandbox.root)


def test_exec_denied_without_approval(tmp_path):
    prompts = []
    sandbox = LocalSandbox(tmp_path / "ws", input_fn=lambda prompt: prompts.append(prompt) or "n")

    result = sandbox.exec("touch ran.txt")

    assert (result.exit_code, result.stderr) == (-1, "denied by user")
    assert not (sandbox.root / "ran.txt").exists()
    assert prompts


def test_exec_runs_after_approval(tmp_path):
    sandbox = LocalSandbox(tmp_path / "ws", input_fn=lambda _: "y")
    assert sandbox.exec("touch ran.txt").exit_code == 0
    assert (sandbox.root / "ran.txt").exists()


def test_exec_hides_secret_env_vars(sandbox, monkeypatch):
    monkeypatch.setenv("FAKE_PROVIDER_API_KEY", "should-not-leak")
    result = sandbox.exec("env")
    # Plain booleans so a failure can't print the env dump (which may hold real keys).
    leaked_name = "FAKE_PROVIDER_API_KEY" in result.stdout
    leaked_value = "should-not-leak" in result.stdout
    assert not leaked_name
    assert not leaked_value


def test_exec_timeout(sandbox):
    result = sandbox.exec("sleep 5", timeout_s=1)
    assert result.exit_code == -1
    assert "timed out" in result.stderr

def _sleep_30_pids() -> set[int]:
    out = subprocess.run(["pgrep", "-f", "sleep 30"], capture_output=True, text=True).stdout
    return {int(pid) for pid in out.split()}


def test_exec_timeout_kills_whole_process_group(sandbox):
    # Ignore unrelated `sleep 30` processes that were already running.
    before = _sleep_30_pids()

    started = time.monotonic()
    result = sandbox.exec("sleep 30 | cat", timeout_s=1)
    elapsed = time.monotonic() - started

    assert elapsed < 3
    assert result.exit_code == -1
    assert result.stderr == "timed out after 1s"

    time.sleep(0.5)
    assert _sleep_30_pids() - before == set()


def test_exec_env_is_allowlisted(sandbox, monkeypatch):
    monkeypatch.setenv("SOME_UNLISTED_VAR", "visible?")
    result = sandbox.exec("env")
    names = {line.split("=", 1)[0] for line in result.stdout.splitlines() if "=" in line}
    assert "PATH" in names
    assert "SOME_UNLISTED_VAR" not in names


# edit_file
def test_edit_file_replaces_single_occurrence(sandbox):
    sandbox.write_file("app.py", "x = 1\ny = 2\n")
    assert sandbox.edit_file("app.py", "y = 2", "y = 3") == "edited app.py: replaced 1 occurrence"
    assert sandbox.read_file("app.py") == "x = 1\ny = 3\n"


def test_edit_file_old_not_found(sandbox):
    sandbox.write_file("app.py", "x = 1\n")
    with pytest.raises(EditError, match="old text not found in app.py"):
        sandbox.edit_file("app.py", "x = 2", "x = 3")
    assert sandbox.read_file("app.py") == "x = 1\n"


def test_edit_file_multiple_matches_reports_count(sandbox):
    sandbox.write_file("app.py", "a = 0\na = 0\na = 0\n")
    with pytest.raises(EditError, match="found 3 times in app.py; include more surrounding context"):
        sandbox.edit_file("app.py", "a = 0", "a = 1")
    assert sandbox.read_file("app.py") == "a = 0\na = 0\na = 0\n"


def test_edit_file_rejects_empty_old(sandbox):
    sandbox.write_file("app.py", "x\n")
    with pytest.raises(EditError, match="must not be empty"):
        sandbox.edit_file("app.py", "", "y")


@pytest.mark.parametrize("path", ["../secret.txt", "sub/../../secret.txt"])
def test_edit_file_path_traversal_rejected(sandbox, tmp_path, path):
    (tmp_path / "secret.txt").write_text("top secret")
    with pytest.raises(PathOutsideSandboxError):
        sandbox.edit_file(path, "top", "no")
    assert (tmp_path / "secret.txt").read_text() == "top secret"


def test_edit_file_symlink_escape_rejected(sandbox, tmp_path):
    (tmp_path / "secret.txt").write_text("top secret")
    (sandbox.root / "link.txt").symlink_to(tmp_path / "secret.txt")
    with pytest.raises(PathOutsideSandboxError):
        sandbox.edit_file("link.txt", "top", "no")
    assert (tmp_path / "secret.txt").read_text() == "top secret"


# Environment block
DEBIAN_PROBE = """\
PRETTY_NAME="Debian GNU/Linux 13 (trixie)"
NAME="Debian GNU/Linux"
VERSION_ID="13"
ID=debian
aarch64
Python 3.12.16
sed (GNU sed) 4.9
/usr/bin/git
"""


def test_parse_probe():
    assert parse_probe(DEBIAN_PROBE) == {
        "os": "Debian GNU/Linux 13 (trixie)",
        "arch": "aarch64",
        "python": "3.12.16",
        "sed": "GNU",
        "tools": ("git",),
    }
    assert parse_probe("") == {"os": "unknown Linux", "arch": "unknown", "python": "", "sed": "", "tools": ()}


def test_environment_block_is_short_and_complete():
    block = format_environment(
        EnvironmentInfo(**parse_probe(DEBIAN_PROBE), network=False, cwd="/workspace")  # type: ignore[arg-type]
    )
    assert block.splitlines() == [
        "Environment:",
        "- OS: Debian GNU/Linux 13 (trixie), aarch64",
        "- Python: 3.12.16",
        "- sed: GNU (sed -i 's/a/b/' f edits in place)",
        "- Tools: git (not installed: curl, node)",
        "- Network: off (no internet access)",
        "- Working directory: /workspace (file tool paths are relative to it)",
    ]
    assert len(block) < 600  # roughly 150 tokens at ~4 chars per token


def test_local_environment_describes_host(sandbox):
    block = sandbox.environment()
    assert block.startswith("Environment:\n")
    expected_os = "macOS" if platform.system() == "Darwin" else platform.system()
    assert expected_os in block or "Linux" in block
    assert platform.machine() in block
    assert "- Network: on" in block
    assert f"- Working directory: {sandbox.root} " in block
    assert sandbox.environment() is block  # computed once
    assert len(block) < 600
