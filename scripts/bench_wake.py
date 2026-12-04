"""Measure sandbox wake-up latency for each hibernate mode.

    uv run python scripts/bench_wake.py [--cycles 20]

For each mode, a throwaway conversation's container is put to sleep and woken
`--cycles` times; the report gives p50/p95 of DockerSandbox.ensure_running()'s
wake_ms. The container and its workspace are deleted afterwards. Not part of
the test suite.
"""

import argparse
import math
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import config  # noqa: E402
from agent.sandbox import DockerSandbox  # noqa: E402

# mode label -> (how to put the container to sleep, the wake kind ensure_running must report)
MODES = {
    "stop/start": (lambda sb: sb.hibernate("stop"), "started"),
    "pause/unpause": (lambda sb: sb.hibernate("pause"), "unpaused"),
    "remove/create": (lambda sb: sb.remove(), "created"),
}


def percentile(values: list[int], pct: float) -> int:
    """Nearest-rank percentile."""
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def docker_output(*args: str) -> str:
    proc = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=30)
    return proc.stdout.strip() if proc.returncode == 0 else f"(failed: {proc.stderr.strip()})"


def bench_mode(label: str, cycles: int, workspaces_dir: Path) -> list[int]:
    sleep, expected_kind = MODES[label]
    sandbox = DockerSandbox(f"bench-{uuid.uuid4().hex[:8]}", workspaces_dir=workspaces_dir)
    try:
        sandbox.ensure_running()  # warm-up: the first create is not part of the sample
        samples = []
        for _ in range(cycles):
            sleep(sandbox)
            wake = sandbox.ensure_running()
            if wake.kind != expected_kind:
                raise RuntimeError(f"{label}: expected wake kind {expected_kind!r}, got {wake.kind!r}")
            if sandbox.exec("true").exit_code != 0:
                raise RuntimeError(f"{label}: container not usable after wake")
            samples.append(wake.wake_ms)
        return samples
    finally:
        sandbox.remove()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cycles", type=int, default=20, help="Sleep/wake cycles per mode (default: 20).")
    args = parser.parse_args()

    print(f"docker context: {docker_output('context', 'show')}")
    print(f"docker server:  {docker_output('version', '--format', '{{.Server.Version}}')}")
    print(f"image:          {config.SANDBOX_IMAGE}")
    print(f"cycles/mode:    {args.cycles}")
    print()
    print(f"{'mode':<15} {'p50_ms':>7} {'p95_ms':>7} {'min_ms':>7} {'max_ms':>7}")

    with tempfile.TemporaryDirectory(prefix="aoa-bench-") as tmp:
        for label in MODES:
            samples = bench_mode(label, args.cycles, Path(tmp))
            print(
                f"{label:<15} {percentile(samples, 50):>7} {percentile(samples, 95):>7} "
                f"{min(samples):>7} {max(samples):>7}",
                flush=True,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
