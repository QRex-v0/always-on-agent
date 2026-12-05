"""Generate (but do not install) the two macOS service plists."""

import argparse
import getpass
import plistlib
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LABEL_PREFIX = "com.always-on-agent"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New directory for the generated files")
    parser.add_argument("--boot", action="store_true", help="Generate LaunchDaemons for the current user")
    args = parser.parse_args()
    python = Path(sys.executable).absolute()
    if sys.prefix == sys.base_prefix:
        parser.error("Run with uv run python so the services use the project virtual environment.")
    docker = shutil.which("docker")
    if not docker:
        parser.error("Install Docker and make its CLI available on PATH first.")
    args.output.mkdir(mode=0o700)
    logs = Path.home() / "Library/Logs/AlwaysOnAgent"
    path = ":".join(dict.fromkeys([str(Path(docker).parent), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]))
    for name, command in (
        ("web", ["web", "--host", "127.0.0.1"]),
        ("worker", ["worker", "--loop", "--sandbox", "docker", "--hibernate", "stop"]),
    ):
        label = f"{LABEL_PREFIX}.{name}"
        job = {
            "Label": label,
            "ProgramArguments": [str(python), "-m", "agent.cli", *command, "--log-file", str(logs / f"{name}.log")],
            "WorkingDirectory": str(ROOT),
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 10,
            "ExitTimeOut": 30,
            "EnvironmentVariables": {
                "HOME": str(Path.home()),
                "PATH": path,
                "SANDBOX_NETWORK": "none",
            },
        }
        if args.boot:
            job["UserName"] = getpass.getuser()
        with (args.output / f"{label}.plist").open("xb") as f:
            plistlib.dump(job, f)


if __name__ == "__main__":
    main()
