"""Compare sandbox sleep/wake for Firecracker microVMs and Docker containers.

    uv run python scripts/bench_firecracker.py [--cycles 20] [--hold-mib 0] [--json out.json]

For each backend and mode, one throwaway conversation's sandbox is put to sleep
and woken `--cycles` times (after one warm-up). Per cycle it records:

    sleep_ms   hibernate (snapshot / stop / pause) or remove
    wake_ms    ensure_running(), measured on the Mac (includes the Docker CLI or the Lima port forward)
    ready_ms   wake_ms plus the first exec("true") round trip: time until a command can run
    asleep     memory held while asleep (Firecracker process RSS / container memory) and disk used
               by the snapshot
    kept       whether a background process started before sleeping is still alive after waking

--hold-mib N starts a background process that holds N MiB of touched memory, so the
snapshot has real content and "kept" shows what survives a sleep. Same method as
scripts/bench_wake.py (nearest-rank percentiles); not part of the test suite.
"""

import argparse
import json
import math
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import config  # noqa: E402
from agent.firecracker import FirecrackerSandbox  # noqa: E402
from agent.sandbox import DockerSandbox  # noqa: E402

HOLD = (
    "python3 -c \"import os, time; b = bytearray({mib} * 2**20); b[::4096] = b'x' * len(b[::4096]); "
    "open('/tmp/hold.pid', 'w').write(str(os.getpid())); time.sleep(10**9)\" >/dev/null 2>&1 & "
    "while [ ! -s /tmp/hold.pid ]; do sleep 0.01; done"
)


def percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    return ordered[max(1, math.ceil(pct / 100 * len(ordered))) - 1]


def _mib(text: str) -> float:
    number, unit = re.fullmatch(r"([\d.]+)\s*([KMGT]?i?B)", text.strip()).groups()
    scale = {"B": 1 / 2**20, "KiB": 1 / 1024, "kB": 1 / 1024, "MiB": 1, "MB": 1, "GiB": 1024, "GB": 1024}[unit]
    return float(number) * scale


def docker_mem_mib(name: str) -> float:
    proc = subprocess.run(
        ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", name], capture_output=True, text=True
    )
    used = proc.stdout.split("/")[0].strip()
    return _mib(used) if used else 0.0


class Backend:
    def __init__(self, name: str, make: Callable[[str], object]) -> None:
        self.name, self.make = name, make


def fc_memory(sb: FirecrackerSandbox) -> tuple[float, float]:
    s = sb.stats()
    ram = (s["rss_bytes"] or 0) / 2**20
    disk = (s["snapshot_mem_allocated_bytes"] + s["snapshot_state_bytes"]) / 2**20
    return ram, disk


def docker_memory(sb: DockerSandbox) -> tuple[float, float]:
    state = sb.status()
    return (docker_mem_mib(sb.name) if state in ("running", "paused") else 0.0), 0.0


def fc_wake(sb: FirecrackerSandbox, **fields) -> tuple[int, str]:
    start = time.perf_counter()
    resp = sb._call("ensure_running", timeout=120, **fields)
    if resp["kind"] == "created":
        sb._probe()  # what ensure_running() does for a new VM, so creates compare with Docker's
    return round((time.perf_counter() - start) * 1000), resp["kind"]


def std_wake(sb) -> tuple[int, str]:
    wake = sb.ensure_running()
    return wake.wake_ms, wake.kind


# label -> (backend, sleep, wake, expected kind)
MODES: dict[str, tuple[str, Callable, Callable, str]] = {
    "fc snapshot/restore (uffd)": ("fc", lambda sb: sb.hibernate("snapshot"), std_wake, "restored"),
    "fc snapshot/restore (file)": ("fc", lambda sb: sb.hibernate("snapshot"), lambda sb: fc_wake(sb, mem_backend="file"), "restored"),
    "fc pause/unpause": ("fc", lambda sb: sb.hibernate("pause"), std_wake, "unpaused"),
    "fc remove/create (template)": ("fc", lambda sb: sb.remove(), std_wake, "created"),
    "fc remove/create (cold boot)": ("fc", lambda sb: sb.remove(), lambda sb: fc_wake(sb, cold=True), "created"),
    "docker stop/start": ("docker", lambda sb: sb.hibernate("stop"), std_wake, "started"),
    "docker pause/unpause": ("docker", lambda sb: sb.hibernate("pause"), std_wake, "unpaused"),
    "docker remove/create": ("docker", lambda sb: sb.remove(), std_wake, "created"),
}


def bench(label: str, cycles: int, hold_mib: int, tmp: Path) -> dict:
    backend, sleep, wake, expected = MODES[label]
    cid = f"bench-{uuid.uuid4().hex[:8]}"
    if backend == "fc":
        sb = FirecrackerSandbox(cid, probe_dir=tmp / "probe")
        memory = fc_memory
    else:
        sb = DockerSandbox(cid, workspaces_dir=tmp / "workspaces")
        memory = docker_memory
    rows = []
    try:
        sb.ensure_running()  # warm-up create, not sampled
        for _ in range(cycles):
            if hold_mib:
                alive = sb.exec("test -s /tmp/hold.pid && test -d /proc/$(cat /tmp/hold.pid)").exit_code == 0
                if not alive:
                    sb.exec("rm -f /tmp/hold.pid; " + HOLD.format(mib=hold_mib), timeout_s=120)
            awake_ram, _ = memory(sb)
            t = time.perf_counter()
            sleep(sb)
            sleep_ms = round((time.perf_counter() - t) * 1000)
            asleep_ram, asleep_disk = memory(sb) if "remove" not in label else (0.0, 0.0)
            t = time.perf_counter()
            wake_ms, kind = wake(sb)
            if kind != expected:
                raise RuntimeError(f"{label}: expected wake kind {expected!r}, got {kind!r}")
            first = sb.exec("true")
            if first.exit_code != 0:
                raise RuntimeError(f"{label}: sandbox not usable after wake: {first.stderr}")
            ready_ms = round((time.perf_counter() - t) * 1000)
            kept = None
            if hold_mib:
                kept = sb.exec("test -s /tmp/hold.pid && test -d /proc/$(cat /tmp/hold.pid)").exit_code == 0
            rows.append(
                {"sleep_ms": sleep_ms, "wake_ms": wake_ms, "ready_ms": ready_ms, "awake_ram_mib": awake_ram,
                 "asleep_ram_mib": asleep_ram, "asleep_disk_mib": asleep_disk, "kept": kept}
            )
    finally:
        sb.remove()
    return {"mode": label, "rows": rows}


def summarize(result: dict) -> dict:
    rows = result["rows"]

    def col(key):
        return [r[key] for r in rows]

    kept = [r["kept"] for r in rows if r["kept"] is not None]
    return {
        "mode": result["mode"],
        "wake_p50": percentile(col("wake_ms"), 50), "wake_p95": percentile(col("wake_ms"), 95),
        "ready_p50": percentile(col("ready_ms"), 50), "ready_p95": percentile(col("ready_ms"), 95),
        "sleep_p50": percentile(col("sleep_ms"), 50), "sleep_p95": percentile(col("sleep_ms"), 95),
        "awake_ram_mib": percentile(col("awake_ram_mib"), 50),
        "asleep_ram_mib": percentile(col("asleep_ram_mib"), 50),
        "asleep_disk_mib": percentile(col("asleep_disk_mib"), 50),
        "kept": f"{sum(kept)}/{len(kept)}" if kept else "-",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cycles", type=int, default=20)
    parser.add_argument("--hold-mib", type=int, default=0, help="background process holding this much memory")
    parser.add_argument("--modes", nargs="*", default=list(MODES), help="subset of modes (default: all)")
    parser.add_argument("--json", type=Path, help="write raw samples here")
    args = parser.parse_args()

    info = FirecrackerSandbox("bench-info")._call("info", timeout=10)
    docker = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"], capture_output=True, text=True).stdout.strip()
    print(f"firecracker: {info['firecracker']}, kernel {info['kernel']}, rootfs {info['rootfs']}")
    print(f"docker:      {docker} ({subprocess.run(['docker', 'context', 'show'], capture_output=True, text=True).stdout.strip()})")
    print(f"image:       {config.SANDBOX_IMAGE}; cycles/mode: {args.cycles}; hold: {args.hold_mib} MiB")
    print()
    header = (f"{'mode':<29} {'wake p50':>8} {'p95':>6} {'ready p50':>9} {'p95':>6} {'sleep p50':>9} {'p95':>6} "
              f"{'RAM awake':>9} {'RAM asleep':>10} {'disk asleep':>11} {'kept':>6}")
    print(header)
    import tempfile

    results = []
    with tempfile.TemporaryDirectory(prefix="aoa-bench-") as tmp:
        for label in args.modes:
            result = bench(label, args.cycles, args.hold_mib, Path(tmp))
            results.append(result)
            s = summarize(result)
            print(
                f"{s['mode']:<29} {s['wake_p50']:>8} {s['wake_p95']:>6} {s['ready_p50']:>9} {s['ready_p95']:>6} "
                f"{s['sleep_p50']:>9} {s['sleep_p95']:>6} {s['awake_ram_mib']:>8.0f}M {s['asleep_ram_mib']:>9.0f}M "
                f"{s['asleep_disk_mib']:>10.0f}M {s['kept']:>6}",
                flush=True,
            )
    if args.json:
        args.json.write_text(json.dumps({"hold_mib": args.hold_mib, "results": results}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
