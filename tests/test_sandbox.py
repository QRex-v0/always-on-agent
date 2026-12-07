import platform
import subprocess
import time

import pytest

from agent import config
from agent.sandbox import (
    DockerSandbox,
    EditError,
    EnvironmentInfo,
    LocalSandbox,
    PathOutsideSandboxError,
    UnsafeNetworkError,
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


@pytest.mark.parametrize("network", ["bridge", "host", "default", "container:aoa-other", "aoa-custom", " none"])
def test_docker_sandbox_refuses_networks_that_reach_the_host(tmp_path, network):
    with pytest.raises(UnsafeNetworkError, match="SANDBOX_NETWORK"):
        DockerSandbox("net-test", network=network, workspaces_dir=tmp_path / "workspaces")


def test_docker_sandbox_refuses_an_unsafe_configured_network(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_NETWORK", "bridge")
    with pytest.raises(UnsafeNetworkError):
        DockerSandbox("net-test", workspaces_dir=tmp_path / "workspaces")


def test_docker_sandbox_accepts_no_network(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_NETWORK", "none")
    assert DockerSandbox("net-test", workspaces_dir=tmp_path / "workspaces").network == "none"
    assert DockerSandbox("net-test", network="none", workspaces_dir=tmp_path / "workspaces").network == "none"
