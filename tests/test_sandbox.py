import subprocess
import time

import pytest

from agent.sandbox import LocalSandbox, PathOutsideSandboxError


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
