"""Break each Firecracker protection on purpose and check that its test fails.

    uv run python scripts/fc_break_it.py [case ...]

For every case: patch one protection out of the source, redeploy to the Lima VM
when the change is in the daemon or the guest, run the test that guards it, and
expect it to FAIL with the named assertion. The source is restored (and the clean
version redeployed) afterwards, even on error. Not part of the test suite.
"""

import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUEST = "firecracker/guest/aoa_guest.py"
DAEMON = "firecracker/fcd.py"
CLIENT = "agent/firecracker.py"
TESTS = "tests/test_firecracker_sandbox.py"


@dataclass
class Case:
    name: str
    protection: str
    file: str
    old: str
    new: str
    test: str
    expect: str  # text that must appear in the failing test's output
    deploy: bool = True
    vm_setup: list[str] = field(default_factory=list)
    vm_teardown: list[str] = field(default_factory=list)


CASES = [
    Case(
        "timeout-killpg",
        "timeout kills the command's cgroup, not just its process group",
        GUEST,
        "        kill_cgroup(cgroup)\n",
        "        os.killpg(proc.pid, signal.SIGKILL)\n",
        "test_timeout_kills_whole_process_tree",
        # The setsid'd sleep keeps the output pipe open, so the exec hangs until the client gives up.
        "FirecrackerError: timed out",
    ),
    Case(
        "env-inherited",
        "commands get a fixed environment, not PID 1's",
        GUEST,
        "        env=COMMAND_ENV,\n",
        "        env={**os.environ, **COMMAND_ENV},\n",
        "test_no_secrets_in_guest",
        "assert ['HOME', 'LAN...', 'PWD', ...] == ['HOME', 'LAN...'PATH', 'PWD']",
    ),
    Case(
        "secret-in-boot-args",
        "nothing secret on the kernel command line (it becomes PID 1's environment)",
        DAEMON,
        'BOOT_ARGS = "console=ttyS0',
        'BOOT_ARGS = "FAKE_PROVIDER_API_KEY=oops console=ttyS0',
        "test_no_secrets_in_guest",
        "assert not True",
    ),
    Case(
        "client-forwards-env",
        "the client sends only the command, never the worker's environment",
        CLIENT,
        'resp = self._call("exec", timeout=timeout_s + _HOST_TIMEOUT_GRACE_S, cmd=cmd, timeout_s=timeout_s)',
        'resp = self._call("exec", timeout=timeout_s + _HOST_TIMEOUT_GRACE_S, cmd=cmd, timeout_s=timeout_s, env=dict(__import__("os").environ))',
        "test_client_sends_no_environment",
        "assert not True",
        deploy=False,
    ),
    Case(
        "network-device",
        "the VM has no network device",
        DAEMON,
        '            # No "network-interfaces": the guest has only loopback.\n',
        '            "network-interfaces": [{"iface_id": "eth0", "host_dev_name": "aoa-tap0"}],\n',
        "test_no_network_device",
        "network-interfaces",
        vm_setup=["sudo ip tuntap add dev aoa-tap0 mode tap user $(id -un)", "sudo ip link set aoa-tap0 up"],
        vm_teardown=["sudo ip link del aoa-tap0"],
    ),
    Case(
        "no-pids-limit",
        "commands share pids.max = 256",
        GUEST,
        '    _write(f"{CMDS_CGROUP}/pids.max", str(PIDS_MAX))\n',
        "",
        "test_resource_limits",
        "assert 'max' == '256'",
    ),
    Case(
        "more-memory",
        "the VM has 1 GiB",
        DAEMON,
        "MEM_MIB = 1024\n",
        "MEM_MIB = 2048\n",
        "test_resource_limits",
        "assert 0 != 0",  # the 1.5 GiB allocation now succeeds
    ),
    Case(
        "no-sync",
        "every command and file write is flushed to the data disk",
        GUEST,
        "    os.sync()\n    duration_ms = round((time.perf_counter() - start) * 1000)",
        "    duration_ms = round((time.perf_counter() - start) * 1000)",
        "test_writes_survive_a_crash_after_restore",
        "assert 'by-shell\\n' == 'by-shell\\nagain\\n'",
    ),
    Case(
        "file-backend",
        "restores copy memory into anonymous huge-page memory (uffd), not file-backed 4 KiB pages",
        DAEMON,
        'MEM_BACKEND = os.environ.get("AOA_FC_MEM_BACKEND", "uffd")',
        'MEM_BACKEND = os.environ.get("AOA_FC_MEM_BACKEND", "file")',
        "test_restored_vm_runs_at_full_speed",
        "process spawn takes",
    ),
    Case(
        "no-clock-sync",
        "the guest clock is reset after a restore",
        DAEMON,
        '        phases["ready_ms"] = _ms(t)\n        phases["clock_skew_ms"] = self._sync_clock()',
        '        phases["ready_ms"] = _ms(t)',
        "test_snapshot_keeps_processes_and_memory",
        "abs(guest_now - time.time()) < 1.0",
    ),
]


def run(cmd: list[str] | str, **kwargs) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, **kwargs)


def deploy() -> None:
    proc = run(["firecracker/setup.sh"], timeout=600)
    if proc.returncode != 0:
        raise RuntimeError(f"setup.sh failed:\n{proc.stdout[-2000:]}{proc.stderr[-2000:]}")


def vm(cmds: list[str]) -> None:
    for cmd in cmds:
        run(["limactl", "shell", "aoa-fc", "--", "sh", "-c", cmd])


def check(case: Case) -> bool:
    path = ROOT / case.file
    original = path.read_text()
    if original.count(case.old) != 1:
        raise RuntimeError(f"{case.name}: patch target not found exactly once in {case.file}")
    try:
        path.write_text(original.replace(case.old, case.new))
        vm(case.vm_setup)
        if case.deploy:
            deploy()
        proc = run(["uv", "run", "pytest", "-q", "-x", f"{TESTS}::{case.test}"], timeout=600)
        output = proc.stdout + proc.stderr
    finally:
        path.write_text(original)
        vm(case.vm_teardown)
    failed = proc.returncode != 0
    matched = case.expect in output
    verdict = "OK  (test failed as intended)" if failed and matched else "BAD"
    print(f"{case.name:<22} {verdict}")
    print(f"    protection: {case.protection}")
    print(f"    test:       {case.test} -> {'FAILED' if failed else 'passed'}")
    if failed:
        line = next((ln.strip() for ln in output.splitlines() if ln.startswith("E ")), "")
        print(f"    first E:    {line[:160]}")
    if failed and not matched:
        print(f"    expected:   {case.expect!r} not in output")
    return failed and matched


def main() -> int:
    wanted = set(sys.argv[1:])
    cases = [c for c in CASES if not wanted or c.name in wanted]
    results = []
    try:
        for case in cases:
            results.append(check(case))
    finally:
        if any(c.deploy for c in cases):
            deploy()  # back to the real code
    print(f"\n{sum(results)}/{len(results)} protections are guarded by a failing test")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
