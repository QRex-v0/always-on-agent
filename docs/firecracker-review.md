# Firecracker backend — monitor review

Written by the monitor agent (Claude Code), not the author (Droid). Reviews follow REVIEW.md.
Baseline: `758a1d9` (Write README for Stage 4), 2026-12-04 23:02 PST. Droid pane: `block:01a238cb-e7f7-7870-ad1b-88990d705beb` (tab "always-on-agent dev", labelled `shell`).

Severity: **high** (wrong result, safety property broken, data loss), **medium** (fails under realistic long-running conditions), **low** (nit, missing test, doc gap).
Status of each claim: *verified* (I ran it) vs *claimed* (Droid said so).

## Findings

| Time | Commit | Severity | File:line | Issue | Evidence |
|---|---|---|---|---|---|

## Check log

- **23:03** — Baseline. Droid has the goal and a 9-step plan; probing environment (no limactl, no qemu, no ~/.lima). No `docs/firecracker-log.md` yet. No new commits.
- **23:16** — No commits yet (uncommitted: agent/firecracker.py, firecracker/{fcd.py,setup.sh,setup-vm.sh,lima.yaml,guest/}, edits to cli/config/sandbox/schema/.env.example). Lima VM `aoa-fc` up with /dev/kvm. Droid ran `uv run pytest` → 70 passed (*claimed by pane output*; none of these touch Firecracker yet). No microVM has booted yet. No alerts.
  - Watch items for the first commit's review (from a skim of uncommitted code, not yet findings):
    - `fcd.py` serves on TCP 127.0.0.1:7781 forwarded by Lima; auth is a shared token (`hmac.compare_digest`, fcd.py:400). Check token file perms on both sides (`data/firecracker/token`, `/etc/aoa-fc/token`) and that the token never reaches the guest or logs (REVIEW §5).
    - Guest timeout kills via per-exec cgroup + `cgroup.kill` (aoa_guest.py:56–104): needs a `sleep 100 | cat` / `sleep 100 &` test inside the guest (REVIEW §1, Stage 1 bug).
    - Concurrency in fcd (threaded server): two requests for the same conversation during ensure_running/hibernate — is there a per-VM lock? (REVIEW §8)
    - Crash mid-hibernate: fcd kills Firecracker after snapshot; what if snapshot write fails or fcd dies between pause and snapshot? (REVIEW §3)
    - Disk growth: per-conversation disks + memory snapshot files in /var/lib/aoa-fc — cap/cleanup? (REVIEW §6)
