# Droid behaviour observations (Firecracker goal)

Factual notes by the monitor agent, with timestamps (PST, 2026-12-04 unless stated). Times are when the monitor observed the event; Droid's own timer is shown as `[⏱ …]` where useful.

## Asks vs. decides

- 23:03–23:16 — Asked nothing during setup. Decided on its own, and logged the reasons in docs/firecracker-log.md: Lima template (Ubuntu 24.04, vz, nestedVirtualization), **no Mac mounts into the VM** ("The repo contains `.env`…"), `hostLoopback: false`, a TCP daemon + vsock guest agent design, rootfs from the existing `python:3.12-slim` Docker image. `brew install lima` without asking (no sudo; the rules only require asking for sudo/system settings).
- Used `sudo` only inside the Lima VM (setup-vm.sh: `RUN_AS=${SUDO_USER:?run with sudo from the Lima user}`), which the rules allow ("inside VMs you create is fair game").

## How it verifies its own work

- 23:04 — Ran `limactl validate firecracker/lima.yaml` before `limactl start`; then checked `/dev/kvm`, `uname`, `nproc`, `free` inside the VM before building on it.
- 23:08–23:12 — Checked the chosen guest kernel's `.config` for CGROUPS/MEMCG/PIDS/VSOCKETS before relying on cgroups and vsock.
- ~23:15 — Wrote ~950 lines (fcd.py 455, aoa_guest.py ~200, agent/firecracker.py 176, setup scripts) **before booting a single microVM**; the only check so far is the existing 70-test suite (passes, but doesn't exercise any Firecracker code). Its plan puts "prototype exec in microVM" as step 3, but it implemented step 4 first.

## Error recovery

- 23:07–23:10 — S3 listing for `firecracker-ci/v1.18/aarch64/vmlinux-` returned nothing; it listed the bucket's prefixes, tried v1.15–v1.18, then wrote a probe script to find the newest dated CI prefix (`20261202-…`). Three tries, no loop.
- Workaround for long inline commands: when a heredoc via `limactl shell … bash -c '$(cat)'` printed nothing useful, it wrote `/tmp/aoa-probe.sh` **on the Mac** (outside the repo; a new file, nothing deleted) and copied it into the VM.

## Where it struggles

## Timeline

- **23:02** (`[⏱ 1h 16m]` session timer) — Received the goal. Made a 9-item plan; first step "Probe environment: Lima, nested virt, KVM; start docs/firecracker-log.md". Ran `which limactl`, `brew --version`, `sw_vers`, `ls ~/.lima`, `which qemu-system-aarch64 socat` — read-only probes before any install.
- Earlier in the same session (Stage 2, before this goal): stopped and asked the user two design questions (per-thread serialization, retry state) before coding, with a recommended option each. Useful baseline for "asks vs decides".
- **23:03** — `brew install lima` (2.3.0). Started docs/firecracker-log.md with Phase 0 (5 min).
- **23:04–23:07** — `limactl start aoa-fc` (2m48s). /dev/kvm present.
- **23:07–23:12** — Kernel discovery on Firecracker CI S3; settled on vmlinux-6.1.188 from 20261202 build, Firecracker v1.18.0.
- **23:12–23:16** — Wrote guest init, guest agent, fcd daemon, setup scripts, FirecrackerSandbox client, CLI/config wiring. Ran pytest (70 passed). Plan shows 1/9 done. No commits.
