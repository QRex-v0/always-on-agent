# Firecracker sandbox backend

`--sandbox firecracker` runs each conversation in its own Firecracker microVM instead of a Docker container. Hibernating writes a memory snapshot and exits the VM. Waking restores it, so running processes, `/tmp`, and the page cache come back as they were. A Docker container restarted with `docker stop`/`start` loses its processes.

```sh
firecracker/setup.sh                                  # once: Lima VM, Firecracker, kernel, rootfs, daemon
uv run agent worker --loop --sandbox firecracker
```

The work log, with the full timeline and every dead end, is in [firecracker-log.md](firecracker-log.md).

## Environment

| | |
|---|---|
| Host | Mac mini M4 Pro, 12 CPUs, 24 GB, macOS 27.2.1 |
| Linux VM | Lima 2.3.0, `vmType: vz`, `nestedVirtualization: true`, Ubuntu 24.04 (kernel 6.8.0-147), 4 vCPU, 8 GiB ([firecracker/lima.yaml](../firecracker/lima.yaml)) |
| Firecracker | v1.18.0 (aarch64 release binary), each VM started by the v1.18.0 jailer |
| Guest kernel | Firecracker CI `vmlinux-6.1.188` (build `20261202-5d68cf7f7993-0`) |
| Guest rootfs | `docker export` of `python:3.12-slim` (`sha256:5b5fe805…`), the same image DockerSandbox uses, plus the guest agent |
| Guest VM | 1 vCPU, 1024 MiB, rootfs read-only, 4 GiB sparse data disk, vsock, no network device |
| Docker (comparison) | OrbStack, Docker server 29.8.2, same image, 1 CPU, 1 GiB, 256 pids |

`/dev/kvm` exists only inside a Linux VM on macOS. Apple's virtualization framework supports nested virtualization on M3 or later with macOS 15 or later, and Lima exposes it as `nestedVirtualization: true`.

## Architecture

```mermaid
flowchart LR
    W["Worker on the Mac<br/>FirecrackerSandbox<br/>(holds API keys)"] -->|"JSON lines over TCP<br/>127.0.0.1:7781 + token"| L["Lima port forward"]
    subgraph Lima VM (Ubuntu 24.04, /dev/kvm)
        L --> D["fcd.py daemon<br/>systemd: aoa-fcd"]
        D -->|"HTTP on api.sock"| F["firecracker<br/>(one per conversation)"]
        D -->|"vsock.sock: CONNECT 52"| F
    end
    subgraph microVM
        F -->|"virtio-vsock"| G["aoa_guest.py (PID 1)<br/>exec / read / write"]
        G --> C["sh -c cmd<br/>in cgroup cmds/exec-N"]
    end
```

How a command reaches the guest:

1. `FirecrackerSandbox.exec(cmd)` (in [agent/firecracker.py](../agent/firecracker.py)) sends `{"op": "exec", "cmd": ..., "timeout_s": ..., "conversation": ..., "token": ...}` to `127.0.0.1:7781`. Lima forwards the port into the VM.
2. The daemon ([firecracker/fcd.py](../firecracker/fcd.py)) checks the token, takes the conversation's lock, removes the token, and connects to the VM's vsock Unix socket. It sends `CONNECT 52`, Firecracker's host-to-guest vsock handshake, and then forwards the request.
3. The guest agent ([firecracker/guest/aoa_guest.py](../firecracker/guest/aoa_guest.py)) creates a cgroup for the command and runs `sh -c cmd` in `/workspace` with a fixed environment (`PATH`, `LANG`, `HOME`). It returns exit code, stdout, stderr, and duration. File tools (`read`, `write`) go the same way. `edit_file` is a read, then the shared `apply_edit()`, then a write.

Guest layout: the kernel mounts the shared rootfs read-only (`/dev/vda`). `/sbin/aoa-init` mounts the conversation's data disk (`/dev/vdb`) and builds an overlay (lower = rootfs, upper = data disk). It then `pivot_root`s and starts the guest agent as PID 1. PID 1 forks the vsock server and then only reaps processes. Everything the model changes persists per conversation, like a container's writable layer.

Lifecycle (`ensure_running` wake kinds and `hibernate` modes):

| Operation | What happens |
|---|---|
| `created` | Copy the template's sparse data disk, restore the template snapshot (an idle VM booted once per rootfs, kernel, and config), set the clock. Falls back to a cold boot if there is no template. |
| `hibernate("snapshot")`, also `"stop"` | Guest `sync`, pause, `PUT /snapshot/create` (Full), kill Firecracker, punch holes for zero blocks in the memory file (`fallocate --dig-holes`). |
| `restored` | New Firecracker process, `PUT /snapshot/load` with the **Uffd** backend. `UffdLoader` copies the snapshot's data extents into guest memory, unregisters userfaultfd, and collapses the memory into huge pages. Then it sets the guest clock and deletes the snapshot. |
| `pause` / `unpaused` | `PATCH /vm Paused/Resumed`. Memory stays allocated. |
| `booted` | Cold boot from the data disk alone. This happens after a crash, or when a snapshot fails to load. |

The safety properties match DockerSandbox, with these differences:

| Property | How | Test |
|---|---|---|
| No secrets in the guest | Nothing from the Mac is mounted into the Lima VM (the repo holds `.env`). Requests carry only `cmd`, `path`, and `content`. Commands get a fixed 3-variable environment. Nothing secret is on the kernel command line. | `test_no_secrets_in_guest`, `test_client_sends_no_environment` |
| No network | No `network-interfaces` in the VM config, so the guest has only `lo`. The Lima VM has `hostLoopback: false`. | `test_no_network_device` |
| Resource limits | 1 vCPU and 1024 MiB from Firecracker's machine config. `pids.max = 256` on the commands' cgroup. Commands have OOM score 0 and the agent -1000, so an OOM kills the command. | `test_resource_limits` |
| Timeouts kill the whole tree | `cgroup.kill` on the command's cgroup. This also catches processes that left the process group with `setsid`, which `timeout -s KILL` (DockerSandbox) misses. | `test_timeout_kills_whole_process_tree` |
| Durability | `sync()` after every command and file write, and before every snapshot | `test_writes_survive_a_crash_after_restore` |
| Isolation | One VM, disk, and vsock per conversation. Clones of the template get different RNG output. | `test_conversations_are_isolated` |
| Jail (if Firecracker itself is escaped) | The jailer starts each Firecracker as its own UID/GID (from 200000), in a chroot holding only that VM's files, its own mount namespace, a cgroup (`memory.max` = guest RAM + 256 MiB, `pids.max` = 64), and the network namespace `aoa-fc-vms`, whose only device is a loopback that is left down. The daemon runs as root; `/var/lib/aoa-fc` and `/etc/aoa-fc/token` are root-only. The escaped UID has no sudo, can't read the token or other VMs' disks and snapshots, and can't connect to the internet, the Lima host, metadata, or the daemon port. | `test_vms_are_jailed` |

## Reproduce

```sh
brew install lima                  # 2.3.0; no sudo needed on the Mac
firecracker/setup.sh               # creates/starts the Lima VM, then installs everything inside it (~3 min first time)
uv run pytest tests/test_firecracker_sandbox.py      # 15 tests; they skip if the daemon is unreachable
uv run python scripts/fc_break_it.py                 # remove each protection, expect its test to fail
uv run python scripts/bench_firecracker.py --cycles 20 [--hold-mib 256]
uv run agent enqueue --conversation fc-demo "create fib.py ..." && uv run agent worker --once --sandbox firecracker
```

`setup.sh` is safe to rerun. Inside the VM it uses `sudo` to install files under `/opt/aoa-fc` and `/etc/aoa-fc` and to manage the `aoa-fcd` systemd unit. The unit runs the daemon as root (the jailer needs it), sets THP to `always`, and creates the `aoa-fc-vms` network namespace. Firecracker runs as a per-VM UID under the jailer, never as the Lima user. The daemon keeps each VM's chroot in `/var/lib/aoa-fc/vms/<conversation>/jail/firecracker/vm<uid>/root` and hard-links the kernel and rootfs into it, so `/opt` and `/var/lib` must be on the same filesystem (otherwise it copies them).

Upgrading from a daemon without the jailer: `setup-vm.sh` stops the old, unjailed Firecracker processes. On its next use, each existing VM's disk moves into its chroot and the VM cold-boots from it (wake kind `booted`). Files are kept, but running processes are lost, because the old snapshot recorded paths outside any chroot. That snapshot is kept as `snapshot.*.pre-jailer`.

## Results

### Wake latency and memory (scripts/bench_firecracker.py, 20 cycles per mode)

Measured on the Mac, so the Firecracker numbers include the Lima port forward and the Docker numbers include the Docker CLI. *wake* is `ensure_running()`. *ready* is wake plus the first `exec("true")` round trip. *sleep* is the hibernate (or remove) call. RAM is the Firecracker process RSS or the container's memory usage. Disk is the snapshot's allocated size. Both backends run inside a Linux VM (Lima and OrbStack). That VM's own memory is not counted.

Idle sandbox ([raw](bench/firecracker-idle.txt)):

| Mode | wake p50 / p95 (ms) | ready p50 / p95 (ms) | sleep p50 (ms) | RAM awake | RAM asleep | disk asleep |
|---|---|---|---|---|---|---|
| fc snapshot/restore (uffd) | 132 / 173 | 212 / 262 | 608 | 76 MiB | **0** | 71 MiB |
| fc snapshot/restore (file backend) | 345 / 398 | 660 / 756 | 761 | 35 MiB | 0 | 71 MiB |
| fc pause/unpause | 2 / 3 | 6 / 27 | 1 | 76 MiB | 76 MiB | 0 |
| fc remove/create (template clone) | 238 / 250 | 268 / 279 | 9 | 77 MiB | 0 | 0 |
| fc remove/create (cold boot) | 365 / 374 | 368 / 377 | 5 | 89 MiB | 0 | 0 |
| docker stop/start | 97 / 108 | 134 / 148 | 127 | 1 MiB | 0 | 0 |
| docker pause/unpause | 90 / 94 | 147 / 157 | 104 | 2 MiB | 2 MiB | 0 |
| docker remove/create | 204 / 225 | 240 / 259 | 119 | 1 MiB | 0 | 0 |

With a background process holding 256 MiB of touched memory ([raw](bench/firecracker-hold256.txt)). *Kept* means the process was still alive after the wake:

| Mode | wake p50 / p95 (ms) | ready p50 / p95 (ms) | sleep p50 (ms) | RAM awake | RAM asleep | disk asleep | kept |
|---|---|---|---|---|---|---|---|
| fc snapshot/restore (uffd) | 227 / 248 | 301 / 323 | 615 | 333 MiB | **0** | 330 MiB | **20/20** |
| fc snapshot/restore (file backend) | 358 / 406 | 668 / 731 | 792 | 37 MiB | 0 | 330 MiB | 20/20 |
| fc pause/unpause | 2 / 3 | 5 / 25 | 1 | 335 MiB | 335 MiB | 0 | 20/20 |
| docker stop/start | 97 / 105 | 135 / 143 | 131 | 261 MiB | 0 | 0 | 0/20 |
| docker pause/unpause | 91 / 96 | 147 / 156 | 104 | 262 MiB | 262 MiB | 0 | 20/20 |
| docker remove/create | 203 / 213 | 235 / 249 | 128 | 262 MiB | 0 | 0 | 0/20 |

What the numbers say:

- **Only the Firecracker snapshot keeps processes while using no RAM asleep.** Docker has to choose between keeping RAM (pause) and losing the process (stop). The snapshot costs about 80–170 ms more to wake than `docker start` (ready p50 212 vs 134 ms idle, 301 vs 135 ms with 256 MiB). It also takes about 0.6 s to go to sleep (sync, a 1 GiB snapshot write, hole punching), but that happens after the turn has finished.
- **Restore cost grows with the memory in use** (uffd copies it eagerly: 132 ms idle, 227 ms with 256 MiB). Disk asleep is roughly the RAM in use (71 MiB idle, 330 MiB).
- **A VM costs about 75 MiB more RAM than a container while awake** (guest kernel, guest page cache, guest agent).
- **Firecracker pause is far faster than Docker pause** (2 ms vs 90 ms). It is one API call on a local socket, while Docker pause goes through the CLI and freezes a cgroup.
- The Docker pause/unpause p50 here (90 ms) is higher than the 40 ms in the README, which came from an earlier single run with nothing else running. This run had the Lima VM running alongside OrbStack.

### Agent turns with the real API

On conversation `fc-fib1`, with `uv run agent worker --once --sandbox firecracker` and `claude-sonnet-5-5`:

| Event | Wake | Steps | Tools |
|---|---|---|---|
| 3: "Create fib.py that prints the first 10 Fibonacci numbers ... use sed -i to change it to print the first 15 and run it again." | `created` in 255 ms | 3 | `write_file` (40 ms), then `python3 fib.py && sed -i 's/range(10)/range(15)/' fib.py && echo ---- && python3 fib.py` (171 ms): 10 numbers, then 15 (… 233, 377) |
| 4: "Run fib.py once more and tell me the last number it prints." | `restored` in 103 ms | 2 | `python3 fib.py \| tail -n 1` (187 ms) → 377 |

GNU `sed -i` worked on the first try, because the Environment block from the probe says "sed: GNU". The second turn found the file from the first turn after a snapshot and restore.

### Tests and break-it checks

`uv run pytest` passes 84 tests (14 of them Firecracker tests, ~40 s). `scripts/fc_break_it.py` removes each protection in turn. In each case, the test that guards it fails (10/10, [raw](bench/fc-break-it.txt)):

| Case | Protection removed | Failing test → first error |
|---|---|---|
| timeout-killpg | `cgroup.kill` replaced by `killpg` | `test_timeout_kills_whole_process_tree` → `FirecrackerError: timed out` (the `setsid` child keeps the pipe open, so the exec hangs) |
| env-inherited | commands inherit PID 1's environment | `test_no_secrets_in_guest` → extra `TERM` in the env names |
| secret-in-boot-args | `FAKE_PROVIDER_API_KEY=oops` on the kernel command line | `test_no_secrets_in_guest` → `assert not True` |
| client-forwards-env | client sends `os.environ` with exec | `test_client_sends_no_environment` → `assert not True` |
| network-device | VM gets a tap NIC | `test_no_network_device` → `assert not [{'iface_id': 'eth0', ...}]` |
| no-pids-limit | `pids.max` not written | `test_resource_limits` → `assert 'max' == '256'` |
| more-memory | 2048 MiB instead of 1024 | `test_resource_limits` → `assert 0 != 0` (1.5 GiB allocation succeeds) |
| no-sync | no `sync()` after commands | `test_writes_survive_a_crash_after_restore` → `assert 'by-shell\n' == 'by-shell\nagain\n'` |
| file-backend | File instead of Uffd restore | `test_restored_vm_runs_at_full_speed` → `process spawn takes 9.9 ms after restore` |
| no-clock-sync | no clock reset on wake | `test_snapshot_keeps_processes_and_memory` → `assert 9.07 < 1.0` (seconds of skew) |

## What failed and why

1. **Nested virtualization made guest memory up to ~1000× slower** than Docker's. Touching 256 MiB took 27.8 s. Even re-touching already-mapped pages was slow (32 MiB: 306–490 ms, against 0.11 ms in Docker). Every 4 KiB stage-2 mapping is expensive with two hypervisor levels. The cold boot (~2.7 s) was mostly Python starting slowly for the same reason. **Fix:** transparent huge pages (`always`) in the Lima VM. Cold boot dropped to ~340 ms and process spawn to 0.3 ms (Docker 0.17 ms).
2. **The File snapshot backend kept restored VMs slow.** Firecracker maps the snapshot file privately, so guest memory stays file-backed 4 KiB pages, and THP never applies. After a restore, process spawn took 8.7 ms. **Fix:** restore with the Uffd backend into anonymous memory, using an eager loader in the daemon (`UFFDIO_COPY` of the data extents, `UFFDIO_UNREGISTER`, `process_madvise(MADV_COLLAPSE)`). Spawn after restore is now 0.8–1.3 ms, and the restore itself got faster (132 vs 345 ms). `MADV_COLLAPSE` first failed with EPERM because `process_madvise` needs CAP_SYS_NICE. The daemon has it as an ambient capability and drops it for Firecracker.
3. **Data loss after a crash** (found by the monitor agent). Guest writes sat in the guest page cache, and the snapshot is deleted on restore. If Firecracker died later, the cold boot from disk lost the whole last turn. **Fix:** `sync()` after every command and write, and before every snapshot, plus a crash test.
4. **Snapshot temp files collided.** `with_suffix(".tmp")` mapped both `snapshot.vmstate` and `snapshot.mem` to `snapshot.tmp`.
5. **Each setup run built a new rootfs.** The hash covered the exported tar, whose bytes differ on every `docker export`. It is now keyed by the image digest.
6. **The guest clock lagged after a restore** by the time spent asleep (seen up to 3 minutes for a template clone). Fixed with a `set_time` call on every wake.
7. **The full snapshot is 1 GiB on disk** for an ~80 MB working set. `fallocate --dig-holes` (0.17 s) makes it sparse.
8. **The guest had no `/dev/fd` or `/dev/stdin`**, which udev or Docker would normally provide. `aoa-init` now creates them and mounts devpts.
9. **Process mistakes:** I first wrote phase times in the log as estimates rather than measurements, and corrected them. I also committed the monitor agent's two files by using `git add -A docs`.

## Limitations

- **macOS only through Lima.** The Mac talks to the daemon through a TCP port forward with a shared token in `data/firecracker/token` (mode 600). Like `.env`, a `--sandbox local` shell command could read it.
- **The Lima VM itself keeps full outbound network, and the Lima user keeps passwordless sudo.** Nothing untrusted runs there any more: Firecracker runs jailed in a network namespace without a route, under its own UID. The Lima user (the Mac user, through `limactl shell`) needs sudo for `setup.sh`. Locking down the Lima VM's own egress would also break `setup.sh`'s downloads.
- **The daemon runs as root** in the Lima VM, because the jailer needs root. It is reachable only through the token-protected port on 127.0.0.1.
- **Disk grows without bound.** Each conversation keeps a data disk and, while asleep, a snapshot (about 70–330 MiB in these runs). Only `remove` deletes them.
- **No network option.** DockerSandbox's `SANDBOX_NETWORK` has no Firecracker equivalent yet (it would need a tap device and NAT in the Lima VM).
- **Commands run as root in the guest.** That matches Docker, but a command could kill the guest agent's server (PID 1 restarts it) or remount filesystems inside its own VM.
- **Restore copies all memory in use** (eager uffd). A VM holding several GiB would take longer to wake. On-demand loading of cold regions would fix that.
- **Writes by background processes** (`cmd &`) made after their command returns are flushed only at the next command or snapshot, so a VM crash in between loses them. A host crash under Docker has the same effect.
- **The daemon's test-only `crash` op** (kill Firecracker without a snapshot) is part of the production protocol, protected only by the token. Anyone with the token can already `remove` a VM.
- **The benchmark ran once, on one machine.** Docker's numbers varied between this run and the README's earlier run (pause/unpause p50 90 ms here vs 40 ms there).
