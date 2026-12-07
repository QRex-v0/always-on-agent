"""fcd: the Firecracker sandbox daemon. Runs inside the Lima VM, as a systemd service.

One microVM per conversation. The agent's worker (on the Mac) sends JSON-line
requests over TCP to 127.0.0.1:7781, which Lima forwards into this VM. Commands
and file operations are relayed to the guest agent over vsock.

    hibernate(snapshot): pause, write a full memory snapshot, kill Firecracker
    ensure_running:      restore the snapshot (or cold-boot), then sync the guest clock

Python standard library only; Ubuntu's python3 is enough.
"""

import argparse
import ctypes
import errno
import fcntl
import hashlib
import hmac
import http.client
import json
import logging
import mmap
import os
import re
import shutil
import signal
import socket
import socketserver
import struct
import subprocess
import threading
import time
from pathlib import Path

OPT = Path("/opt/aoa-fc")
STATE = Path("/var/lib/aoa-fc")
FIRECRACKER = OPT / "bin" / "firecracker"
JAILER = OPT / "bin" / "jailer"
# A plain copy of the current Firecracker, under a fixed name: the jailer names each VM's
# chroot and cgroup after the exec file, and those paths must not change on an upgrade.
JAIL_EXEC = OPT / "jail" / "firecracker"
# Each VM's Firecracker runs under the jailer with its own UID/GID from this range (below the
# Lima user's subordinate IDs, which start at 524288), its own chroot and cgroup, and in a
# network namespace that has only a loopback device, left down.
JAIL_UID_BASE = 200000
JAIL_UID_COUNT = 100000
NETNS = Path("/run/netns/aoa-fc-vms")
CGROUP_ROOT = Path("/sys/fs/cgroup") / JAIL_EXEC.name
KERNEL = OPT / "vmlinux"
ROOTFS = OPT / "rootfs.ext4"  # symlink to the current rootfs-<hash>.ext4
TOKEN_FILE = Path("/etc/aoa-fc/token")
LISTEN = ("127.0.0.1", 7781)

# Same limits as DockerSandbox: 1 vCPU, 1 GiB; the guest agent caps commands at 256 pids.
VCPUS = 1
MEM_MIB = 1024
DATA_DISK_BYTES = 4 * 1024**3
GUEST_CID = 3
GUEST_PORT = 52
BOOT_ARGS = "console=ttyS0 reboot=k panic=1 pci=off quiet root=/dev/vda ro rootwait init=/sbin/aoa-init"
# How snapshots are loaded: "uffd" (eager copy into anonymous memory, see UffdLoader) or "file"
# (Firecracker maps the snapshot file; pages load lazily on first touch).
MEM_BACKEND = os.environ.get("AOA_FC_MEM_BACKEND", "uffd")
_SLUG = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")
# Guest memory plus room for Firecracker itself; pids for its threads.
JAIL_CGROUP = [f"memory.max={(MEM_MIB + 256) * 1024**2}", "pids.max=64"]
_uid_lock = threading.Lock()

log = logging.getLogger("fcd")


class FcdError(Exception):
    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def _ms(start: float) -> int:
    return round((time.perf_counter() - start) * 1000)


def _allocated_bytes(path: Path) -> int:
    try:
        return path.stat().st_blocks * 512
    except FileNotFoundError:
        return 0


# userfaultfd ioctls and syscalls (aarch64 and x86_64 share these numbers for the ioctls).
_UFFDIO_COPY = 0xC028AA03  # _IOWR(0xAA, 0x03, struct uffdio_copy), 40 bytes
_UFFDIO_UNREGISTER = 0x8010AA01  # _IOR(0xAA, 0x01, struct uffdio_range), 16 bytes
_MADV_COLLAPSE = 25
_SYS_PIDFD_OPEN = {"aarch64": 434, "x86_64": 434}
_SYS_PROCESS_MADVISE = {"aarch64": 440, "x86_64": 440}
_HUGE = 2 * 1024**2
_COPY_CHUNK = 8 * 1024**2


class UffdLoader:
    """Load a memory snapshot eagerly through userfaultfd, then give the memory back to the kernel.

    With the File backend, Firecracker maps the snapshot file privately, so guest
    memory stays file-backed 4 KiB pages forever. Under nested virtualization each
    4 KiB stage-2 mapping is expensive: a restored VM ran ~30x slower at process
    creation than a cold-booted one. With the Uffd backend, guest memory is
    anonymous. This loader copies every non-hole extent of the snapshot into it,
    unregisters the ranges (later faults are ordinary anonymous faults, which
    transparent huge pages can serve), and collapses the copied ranges into huge
    pages with process_madvise(MADV_COLLAPSE).
    """

    def __init__(self, sock_path: Path, mem_file: Path) -> None:
        self.sock_path = sock_path
        self.mem_file = mem_file
        self.stats: dict[str, int] = {}
        self.error: BaseException | None = None
        sock_path.unlink(missing_ok=True)
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(sock_path))
        self._listener.listen(1)
        self._listener.settimeout(30)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def join(self, timeout: float) -> None:
        self._thread.join(timeout)
        if self._thread.is_alive():
            raise FcdError("TimeoutError", "uffd loader did not finish")
        if self.error is not None:
            raise FcdError("RuntimeError", f"uffd loader failed: {self.error}")

    def _run(self) -> None:
        try:
            self._load()
        except BaseException as exc:  # noqa: BLE001 - reported through join()
            self.error = exc
            log.exception("uffd loader failed")
        finally:
            self._listener.close()
            self.sock_path.unlink(missing_ok=True)

    def _load(self) -> None:
        conn, _ = self._listener.accept()
        with conn:
            conn.settimeout(30)
            msg, fds, _, _ = socket.recv_fds(conn, 1 << 16, 1)
            pid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
        if not fds:
            raise RuntimeError("Firecracker sent no userfaultfd")
        uffd = fds[0]
        regions = json.loads(msg)
        t = time.perf_counter()
        copied = 0
        extents: list[tuple[int, int]] = []
        with open(self.mem_file, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            mm = mmap.mmap(f.fileno(), size, flags=mmap.MAP_PRIVATE, prot=mmap.PROT_READ | mmap.PROT_WRITE)
            anchor = ctypes.c_char.from_buffer(mm)
            try:
                base = ctypes.addressof(anchor)
                for region in regions:
                    for start, end in _data_extents(f.fileno(), region["offset"], region["offset"] + region["size"]):
                        dst = region["base_host_virt_addr"] + (start - region["offset"])
                        copied += _uffd_copy(uffd, dst, base + start, end - start)
                        extents.append((dst, end - start))
            finally:
                del anchor
                mm.close()
        self.stats["copy_ms"] = _ms(t)
        self.stats["copied_mb"] = round(copied / 1024**2)
        for region in regions:
            fcntl.ioctl(uffd, _UFFDIO_UNREGISTER, struct.pack("QQ", region["base_host_virt_addr"], region["size"]))
        os.close(uffd)
        t = time.perf_counter()
        self.stats["collapsed_mb"] = _collapse(pid, extents)
        self.stats["collapse_ms"] = _ms(t)


def _allocate_uid() -> int:
    """A UID (and GID) no other VM or template uses. Caller holds _uid_lock."""
    used = set()
    for path in [*STATE.glob("vms/*/uid"), *STATE.glob("templates/*/uid")]:
        try:
            used.add(int(path.read_text()))
        except (OSError, ValueError):
            continue
    for uid in range(JAIL_UID_BASE, JAIL_UID_BASE + JAIL_UID_COUNT):
        if uid not in used:
            return uid
    raise FcdError("RuntimeError", "no free VM uid")


def _link(src: Path, dst: Path) -> None:
    """Put src at dst inside a chroot: a hard link (same filesystem), else a sparse copy."""
    if dst.exists() and (not src.exists() or os.path.samefile(src, dst)):
        return
    tmp = dst.with_name(dst.name + ".tmp")
    tmp.unlink(missing_ok=True)
    try:
        os.link(src, tmp)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        subprocess.run(["cp", "--sparse=always", str(src), str(tmp)], check=True)
    os.replace(tmp, dst)


def _data_extents(fd: int, start: int, end: int):
    """(start, end) file ranges in [start, end) that hold data, skipping holes."""
    pos = start
    while pos < end:
        try:
            data = os.lseek(fd, pos, os.SEEK_DATA)
        except OSError:  # ENXIO: only holes from here on
            return
        if data >= end:
            return
        hole = min(os.lseek(fd, data, os.SEEK_HOLE), end)
        yield data, hole
        pos = hole


def _uffd_copy(uffd: int, dst: int, src: int, length: int) -> int:
    done = 0
    while done < length:
        n = min(_COPY_CHUNK, length - done)
        buf = bytearray(struct.pack("QQQQq", dst + done, src + done, n, 0, 0))
        try:
            fcntl.ioctl(uffd, _UFFDIO_COPY, buf)
        except OSError as exc:
            copied = struct.unpack_from("q", buf, 32)[0]
            if exc.errno == errno.EAGAIN and copied > 0:
                done += copied
                continue
            if exc.errno == errno.EEXIST:  # already populated by a racing fault: skip one page
                done += max(copied, 0) + 4096
                continue
            raise
        done += n
    return length


def _collapse(pid: int, extents: list[tuple[int, int]]) -> int:
    """Collapse the copied ranges (2 MiB aligned) into huge pages. Best effort; returns MiB collapsed."""
    arch = os.uname().machine
    libc = ctypes.CDLL(None, use_errno=True)
    pidfd = libc.syscall(_SYS_PIDFD_OPEN[arch], pid, 0)
    if pidfd < 0:
        return 0
    try:
        total = 0
        for addr, length in extents:
            start = (addr + _HUGE - 1) & ~(_HUGE - 1)
            end = (addr + length) & ~(_HUGE - 1)
            if end <= start:
                continue
            iov = (ctypes.c_uint64 * 2)(start, end - start)
            if libc.syscall(_SYS_PROCESS_MADVISE[arch], pidfd, iov, 1, _MADV_COLLAPSE, 0) >= 0:
                total += end - start
            else:
                log.info("MADV_COLLAPSE %#x+%#x: errno %s", start, end - start, ctypes.get_errno())
        return total // 1024**2
    finally:
        os.close(pidfd)

class VM:
    def __init__(self, slug: str, directory: Path | None = None) -> None:
        if not _SLUG.fullmatch(slug) or slug in (".", ".."):
            raise FcdError("ValueError", f"bad conversation slug: {slug!r}")
        self.slug = slug
        self.dir = directory or STATE / "vms" / slug
        # Files only the daemon uses stay in self.dir; Firecracker's files are in its chroot.
        self.uid_file = self.dir / "uid"
        self.pid_file = self.dir / "fc.pid"
        self.rootfs_file = self.dir / "rootfs"  # which rootfs image this VM was created with
        self.log_file = self.dir / "firecracker.log"
        self._proc: subprocess.Popen | None = None
        self.mem_backend: str | None = None  # per-request override of MEM_BACKEND (benchmarks)

    # ---- jail ----------------------------------------------------------------

    @property
    def uid(self) -> int | None:
        try:
            return int(self.uid_file.read_text())
        except (FileNotFoundError, ValueError):
            return None

    @property
    def jail_id(self) -> str:
        return f"vm{self.uid}"

    @property
    def root(self) -> Path:
        """The chroot the jailer builds: <base>/<exec name>/<id>/root. Paths in the VM config are relative to it."""
        if self.uid is None:
            return self.dir / "jail" / "unallocated"
        return self.dir / "jail" / JAIL_EXEC.name / self.jail_id / "root"

    api_sock = property(lambda self: self.root / "api.sock")
    vsock = property(lambda self: self.root / "vsock.sock")
    data = property(lambda self: self.root / "data.ext4")
    snap_state = property(lambda self: self.root / "snapshot.vmstate")
    snap_mem = property(lambda self: self.root / "snapshot.mem")

    def _prepare_jail(self) -> None:
        """Give the VM its own UID and a chroot only the daemon (root) and that UID can enter."""
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chown(self.dir, 0, 0)
        os.chmod(self.dir, 0o700)
        if self.uid is None:
            with _uid_lock:
                self.uid_file.write_text(str(_allocate_uid()))
        self.root.mkdir(parents=True, exist_ok=True)
        self._migrate()
        os.chown(self.root, self.uid, self.uid)
        os.chmod(self.root, 0o700)

    def _migrate(self) -> None:
        """Move a disk from the pre-jailer layout (files directly in self.dir) into the chroot.

        Its snapshot recorded paths outside any chroot, so it is kept aside and the VM
        cold-boots from its disk, as after a crash.
        """
        old = self.dir / "data.ext4"
        if not old.exists():
            return
        if not self.data.exists():
            os.replace(old, self.data)
            log.info("%s: moved its disk into the jail", self.slug)
        for name in ("snapshot.vmstate", "snapshot.mem"):
            if (self.dir / name).exists():
                os.replace(self.dir / name, self.dir / f"{name}.pre-jailer")
        for name in ("api.sock", "vsock.sock", "vm_config.json"):
            (self.dir / name).unlink(missing_ok=True)

    def _own(self, *paths: Path) -> None:
        for path in paths:
            if path.exists():
                os.chown(path, self.uid, self.uid)
                os.chmod(path, 0o600)

    # ---- state -------------------------------------------------------------

    def pid(self) -> int | None:
        try:
            pid = int(self.pid_file.read_text())
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except (FileNotFoundError, ValueError, ProcessLookupError):
            return None
        # Guard against PID reuse: the process must be this VM's jailed Firecracker (or the
        # jailer just before it execs Firecracker; both carry the jail id).
        if self.uid is None or b"firecracker" not in cmdline or f"\0--id\0{self.jail_id}\0".encode() not in cmdline:
            return None
        if Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].startswith("Z"):
            return None
        return pid

    def state(self) -> str | None:
        if (self.dir / "data.ext4").exists():
            self._prepare_jail()
        if self.pid() is not None:
            info = self._api("GET", "/")
            return {"Running": "running", "Paused": "paused"}.get(info.get("state"), "starting")
        if self.snap_state.exists() and self.snap_mem.exists():
            return "snapshotted"
        if self.data.exists():
            return "stopped"
        return None

    # ---- lifecycle ---------------------------------------------------------

    def ensure_running(self, cold: bool = False) -> dict:
        start = time.perf_counter()
        state = self.state()
        phases: dict[str, int] = {}
        if state == "running":
            kind = "already_running"
        elif state == "paused":
            self._api("PATCH", "/vm", {"state": "Resumed"})
            phases["clock_skew_ms"] = self._sync_clock()
            kind = "unpaused"
        elif state == "snapshotted":
            kind = self._restore(phases)
        elif state == "stopped":
            self._boot(phases)
            kind = "booted"
        elif state is None:
            self._create(phases, cold)
            kind = "created"
        else:
            raise FcdError("RuntimeError", f"VM {self.slug} is in state {state}")
        return {"kind": kind, "wake_ms": _ms(start), "phases": phases}

    def hibernate(self, mode: str) -> dict:
        start = time.perf_counter()
        state = self.state()
        if mode == "none" or state not in ("running", "paused"):
            return {"done": False, "state": state, "ms": 0}
        if mode == "pause":
            if state == "running":
                self._api("PATCH", "/vm", {"state": "Paused"})
            return {"done": True, "state": "paused", "ms": _ms(start)}
        if mode != "snapshot":
            raise FcdError("ValueError", f"unknown hibernate mode {mode!r}")
        if state == "paused":
            self._api("PATCH", "/vm", {"state": "Resumed"})
        # The disk must hold everything the memory snapshot's page cache does: a restore
        # deletes the snapshot, and a later crash cold-boots from the disk alone.
        self.guest({"op": "sync"}, timeout=60)
        self._api("PATCH", "/vm", {"state": "Paused"})
        paused_ms = _ms(start)
        tmp_state = self.snap_state.with_name(self.snap_state.name + ".tmp")
        tmp_mem = self.snap_mem.with_name(self.snap_mem.name + ".tmp")
        try:
            self._api(
                "PUT",
                "/snapshot/create",
                {"snapshot_type": "Full", "snapshot_path": tmp_state.name, "mem_file_path": tmp_mem.name},
                timeout=120,
            )
        except FcdError:
            tmp_state.unlink(missing_ok=True)
            tmp_mem.unlink(missing_ok=True)
            raise  # the VM stays paused; the next ensure_running resumes it
        # Rename only after both files are complete, so a crash never leaves a half snapshot.
        os.replace(tmp_mem, self.snap_mem)
        os.replace(tmp_state, self.snap_state)
        snapshot_ms = _ms(start) - paused_ms
        self._kill()
        # A Full snapshot writes every guest page, mostly zeros (1 GiB on disk for ~80 MB
        # in use). Punching holes for the zero blocks makes the file sparse; restore reads
        # holes back as zeros.
        t = time.perf_counter()
        subprocess.run(["fallocate", "--dig-holes", str(self.snap_mem)], check=True, capture_output=True)
        return {
            "done": True,
            "state": "snapshotted",
            "ms": _ms(start),
            "phases": {"pause_ms": paused_ms, "snapshot_ms": snapshot_ms, "sparsify_ms": _ms(t)},
        }

    def remove(self) -> None:
        self._kill()
        shutil.rmtree(self.dir, ignore_errors=True)

    def stats(self) -> dict:
        pid = self.pid()
        rss_kib = None
        if pid is not None:
            for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    rss_kib = int(line.split()[1])
        return {
            "state": self.state(),
            "pid": pid,
            "rss_bytes": None if rss_kib is None else rss_kib * 1024,
            "snapshot_mem_bytes": self.snap_mem.stat().st_size if self.snap_mem.exists() else 0,
            "snapshot_mem_allocated_bytes": _allocated_bytes(self.snap_mem),
            "snapshot_state_bytes": _allocated_bytes(self.snap_state),
            "data_disk_allocated_bytes": _allocated_bytes(self.data),
        }

    def machine_config(self) -> dict:
        return self._api("GET", "/vm/config")

    # ---- internals -----------------------------------------------------------

    def _create(self, phases: dict, cold: bool) -> None:
        """New VM: clone the booted template snapshot if there is one (and not `cold`), else cold-boot."""
        template = Template.current()
        if template.ready() and not cold:
            t = time.perf_counter()
            self._prepare_jail()
            tmp = self.data.with_name(self.data.name + ".tmp")
            subprocess.run(["cp", "--sparse=always", str(template.vm.data), str(tmp)], check=True)
            self._own(tmp)
            os.replace(tmp, self.data)
            self.rootfs_file.write_text(template.rootfs)
            phases["disk_ms"] = _ms(t)
            phases["template"] = template.key
            try:
                self._load_snapshot(template.vm.snap_state, template.vm.snap_mem, phases, consume=False)
                return
            except FcdError as exc:
                log.error("%s: template restore failed, cold-booting instead: %s", self.slug, exc)
                self._kill()
                self.data.unlink(missing_ok=True)
        t = time.perf_counter()
        self._create_disk()
        phases["disk_ms"] = _ms(t)
        self._boot(phases)

    def _create_disk(self) -> None:
        self._prepare_jail()
        tmp = self.data.with_suffix(".tmp")
        with open(tmp, "wb") as f:
            f.truncate(DATA_DISK_BYTES)
        subprocess.run(["mkfs.ext4", "-q", "-F", "-L", "aoa-data", str(tmp)], check=True, capture_output=True)
        self._own(tmp)
        os.replace(tmp, self.data)
        self.rootfs_file.write_text(str(ROOTFS.resolve()))

    def _rootfs(self) -> str:
        return self.rootfs_file.read_text().strip() if self.rootfs_file.exists() else str(ROOTFS.resolve())

    def _config(self) -> dict:
        return {
            "boot-source": {"kernel_image_path": "vmlinux", "boot_args": BOOT_ARGS},
            # Every path is relative to the VM's chroot (Firecracker's cwd), where the kernel
            # and rootfs are hard-linked. Snapshots record these paths, so a template snapshot
            # restored in another VM's chroot opens that VM's disk and vsock socket.
            "drives": [
                {"drive_id": "rootfs", "path_on_host": "rootfs.ext4", "is_root_device": True, "is_read_only": True},
                {"drive_id": "data", "path_on_host": self.data.name, "is_root_device": False, "is_read_only": False},
            ],
            "machine-config": {"vcpu_count": VCPUS, "mem_size_mib": MEM_MIB},
            "vsock": {"guest_cid": GUEST_CID, "uds_path": self.vsock.name},
            # No "network-interfaces": the guest has only loopback.
        }

    def _spawn(self, config: dict | None) -> None:
        self._prepare_jail()
        root = self.root
        # What the jailer makes on every start (device nodes, its copy of Firecracker) and
        # what a killed Firecracker leaves behind.
        for name in ("dev", "run", "sys"):
            shutil.rmtree(root / name, ignore_errors=True)
        for name in (JAIL_EXEC.name, f"{JAIL_EXEC.name}.pid", "api.sock", "vsock.sock", "uffd.sock"):
            (root / name).unlink(missing_ok=True)
        self._remove_cgroup()
        _link(KERNEL.resolve(), root / "vmlinux")
        _link(Path(self._rootfs()), root / "rootfs.ext4")
        self._own(self.data, self.snap_state, self.snap_mem)
        argv = [
            str(JAILER),
            "--id", self.jail_id,
            "--exec-file", str(JAIL_EXEC),
            "--uid", str(self.uid),
            "--gid", str(self.uid),
            "--chroot-base-dir", str(self.dir / "jail"),
            "--netns", str(NETNS),
            "--cgroup-version", "2",
        ]
        for setting in JAIL_CGROUP:
            argv += ["--cgroup", setting]
        argv += ["--", "--api-sock", "api.sock"]
        if config is not None:
            (root / "vm_config.json").write_text(json.dumps(config, indent=2))
            argv += ["--config-file", "vm_config.json"]
        with open(self.log_file, "wb") as logf:
            self._proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=logf,
                stderr=subprocess.STDOUT,
                start_new_session=True,  # survives a daemon restart (the unit uses KillMode=process)
                env={"PATH": "/usr/bin:/bin"},
            )
        self.pid_file.write_text(str(self._proc.pid))

    def _remove_cgroup(self) -> None:
        try:
            (CGROUP_ROOT / self.jail_id).rmdir()
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("%s: could not remove cgroup %s: %s", self.slug, self.jail_id, exc)

    def _boot(self, phases: dict) -> None:
        t = time.perf_counter()
        self._spawn(self._config())
        self._wait_ready(30)
        phases["boot_to_ready_ms"] = _ms(t)

    def _restore(self, phases: dict) -> str:
        try:
            self._load_snapshot(self.snap_state, self.snap_mem, phases, consume=True)
        except FcdError as exc:
            # A snapshot that won't load is moved aside; the disk alone still boots.
            log.error("%s: snapshot load failed, cold-booting instead: %s", self.slug, exc)
            self._kill()
            for path in (self.snap_state, self.snap_mem):
                if path.exists():
                    os.replace(path, path.with_suffix(path.suffix + ".failed"))
            self._boot(phases)
            return "booted"
        return "restored"

    def _load_snapshot(self, state_file: Path, mem_file: Path, phases: dict, *, consume: bool) -> None:
        t = time.perf_counter()
        self._spawn(None)
        self._wait_api(5)
        phases["spawn_ms"] = _ms(t)
        t = time.perf_counter()
        backend = self.mem_backend or MEM_BACKEND
        root = self.root
        # Firecracker only sees its chroot: a template's files are put there first.
        borrowed: list[Path] = []
        state_name = state_file.name
        if state_file.parent != root:
            state_name = "template.vmstate"
            shutil.copyfile(state_file, root / state_name)
            self._own(root / state_name)
            borrowed.append(root / state_name)
        loader = None
        if backend == "uffd":
            # The daemon reads the memory file itself; only the socket is in the chroot.
            loader = UffdLoader(root / "uffd.sock", mem_file)
            os.chown(loader.sock_path, self.uid, self.uid)
            mem = {"backend_type": "Uffd", "backend_path": loader.sock_path.name}
        else:
            mem_name = mem_file.name
            if mem_file.parent != root:
                mem_name = "template.mem"
                _link(mem_file, root / mem_name)
                borrowed.append(root / mem_name)
            mem = {"backend_type": "File", "backend_path": mem_name}
        try:
            self._api(
                "PUT",
                "/snapshot/load",
                {"snapshot_path": state_name, "mem_backend": mem, "resume_vm": True},
                timeout=60,
            )
        finally:
            for path in borrowed:  # Firecracker has read the state and mapped the memory
                path.unlink(missing_ok=True)
        if loader is not None:
            loader.join(60)
            phases.update(loader.stats)
        phases["load_ms"] = _ms(t)
        phases["mem_backend"] = backend
        if consume:
            # The memory file stays mapped by Firecracker, so unlinking is safe. Deleting the
            # snapshot now means a later crash cold-boots from the disk instead of restoring
            # memory that no longer matches it.
            state_file.unlink()
            mem_file.unlink()
        t = time.perf_counter()
        self._wait_ready(10)
        phases["ready_ms"] = _ms(t)
        phases["clock_skew_ms"] = self._sync_clock()

    def _sync_clock(self) -> int:
        return self.guest({"op": "set_time", "epoch_ns": time.time_ns()}, timeout=5)["skew_ms"]

    def _kill(self) -> None:
        pid = self.pid()
        if pid is not None:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if self._proc is not None and self._proc.pid == pid:
                self._proc.wait(timeout=10)
            else:
                deadline = time.monotonic() + 10
                while Path(f"/proc/{pid}").exists() and time.monotonic() < deadline:
                    time.sleep(0.005)
        self._proc = None
        for path in (self.pid_file, self.api_sock, self.vsock):
            path.unlink(missing_ok=True)
        if self.uid is not None:
            self._remove_cgroup()

    def _wait_api(self, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.connect(str(self.api_sock))
                return
            except (FileNotFoundError, ConnectionRefusedError):
                self._check_alive()
                time.sleep(0.001)
        raise FcdError("TimeoutError", f"Firecracker API for {self.slug} did not come up in {timeout_s}s")

    def _wait_ready(self, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                self.guest({"op": "ping"}, timeout=1)
                return
            except (OSError, FcdError):
                self._check_alive()
                time.sleep(0.002)
        raise FcdError("TimeoutError", f"guest agent in {self.slug} not ready after {timeout_s}s; see {self.log_file}")

    def _check_alive(self) -> None:
        if self._proc is not None and self._proc.poll() is not None:
            tail = self.log_file.read_text(errors="replace")[-2000:] if self.log_file.exists() else ""
            raise FcdError("RuntimeError", f"Firecracker exited with {self._proc.returncode}: {tail}")

    def _api(self, method: str, path: str, body: dict | None = None, timeout: float = 10) -> dict:
        conn = _UnixHTTPConnection(str(self.api_sock), timeout)
        try:
            payload = None if body is None else json.dumps(body)
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except OSError as exc:
            raise FcdError("RuntimeError", f"Firecracker API {method} {path} failed: {exc}") from exc
        finally:
            conn.close()
        if resp.status >= 300:
            raise FcdError("RuntimeError", f"Firecracker API {method} {path}: {resp.status} {data.decode(errors='replace')}")
        return json.loads(data) if data else {}

    def guest(self, req: dict, timeout: float) -> dict:
        """Send one request to the guest agent over Firecracker's vsock bridge."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(self.vsock))
            s.sendall(f"CONNECT {GUEST_PORT}\n".encode())
            with s.makefile("rb") as reader:
                ack = reader.readline()
                if not ack.startswith(b"OK "):
                    raise FcdError("ConnectionError", f"vsock connect refused: {ack!r}")
                s.sendall(json.dumps(req).encode() + b"\n")
                line = reader.readline()
        if not line:
            raise FcdError("ConnectionError", "guest agent closed the connection")
        resp = json.loads(line)
        if not resp.pop("ok"):
            raise FcdError(resp["error"], resp["message"])
        return resp


class Template:
    """A booted, idle VM with an empty data disk, snapshotted once per rootfs/kernel/config.

    A new conversation copies the template's disk (sparse, ~70 MB) and restores its
    memory snapshot, instead of booting a kernel and starting Python. The template's
    memory file is mapped privately, so clones share its unchanged pages and never
    modify it.
    """

    _lock = threading.Lock()

    def __init__(self) -> None:
        self.rootfs = str(ROOTFS.resolve())
        probe = VM("template", STATE / "templates" / "probe")
        identity = {
            "firecracker": FIRECRACKER.resolve().name,
            "kernel": KERNEL.resolve().name,
            "config": probe._config(),  # chroot-relative paths, so this is the same for every VM
            "rootfs": Path(self.rootfs).name,
            "jail": [JAILER.resolve().name, JAIL_CGROUP],
            "disk": DATA_DISK_BYTES,
            "port": GUEST_PORT,
        }
        self.key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:12]
        self.dir = STATE / "templates" / self.key
        self.vm = VM("template", self.dir)

    @classmethod
    def current(cls) -> "Template":
        template = cls()
        with cls._lock:
            if not template.ready():
                try:
                    template.build()
                except Exception:  # noqa: BLE001 - creating VMs still works without a template (cold boot)
                    log.exception("template build failed; new VMs will cold-boot")
        return template

    def ready(self) -> bool:
        return (self.dir / "ready").exists()

    def build(self) -> None:
        start = time.perf_counter()
        building = VM("template", self.dir.with_name(self.key + ".building"))
        shutil.rmtree(building.dir, ignore_errors=True)
        building._create_disk()
        building._boot({})
        building.hibernate("snapshot")
        # Clones read these from their own UIDs: the File backend maps the memory file in
        # their chroot, and the state file is copied there.
        for path in (building.snap_state, building.snap_mem):
            os.chown(path, 0, 0)
            os.chmod(path, 0o644)
        (building.dir / "ready").write_text(json.dumps({"built_ms": _ms(start)}))
        shutil.rmtree(self.dir, ignore_errors=True)
        os.replace(building.dir, self.dir)
        for old in self.dir.parent.iterdir():  # templates for older rootfs/kernel/config
            if old != self.dir:
                shutil.rmtree(old, ignore_errors=True)
        log.info("built template %s in %s ms", self.key, _ms(start))


class Daemon:
    def __init__(self, token: str) -> None:
        self.token = token
        self._vms: dict[str, VM] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._mutex = threading.Lock()

    def _vm(self, slug: str) -> tuple[VM, threading.Lock]:
        with self._mutex:
            if slug not in self._vms:
                self._vms[slug] = VM(slug)
                self._locks[slug] = threading.Lock()
            return self._vms[slug], self._locks[slug]

    def handle(self, req: dict) -> dict:
        if not hmac.compare_digest(str(req.get("token", "")), self.token):
            raise FcdError("PermissionError", "bad token")
        op = req.get("op")
        if op == "info":
            version = subprocess.run([str(FIRECRACKER), "--version"], capture_output=True, text=True).stdout.split("\n")[0]
            return {"firecracker": version, "kernel": KERNEL.resolve().name, "rootfs": ROOTFS.resolve().name}
        if op == "template":
            template = Template.current()
            return {"key": template.key, "ready": template.ready()}
        if op == "list":
            vms = STATE / "vms"
            return {"vms": sorted(p.name for p in vms.iterdir()) if vms.exists() else []}
        vm, lock = self._vm(req["conversation"])
        with lock:
            if op == "ensure_running":
                vm.mem_backend = req.get("mem_backend")
                try:
                    return vm.ensure_running(cold=bool(req.get("cold")))
                finally:
                    vm.mem_backend = None
            if op == "hibernate":
                return vm.hibernate(req["mode"])
            if op == "status":
                return {"state": vm.state()}
            if op == "stats":
                return vm.stats()
            if op == "machine_config":
                return vm.machine_config()
            if op == "remove":
                vm.remove()
                return {}
            if op == "crash":  # tests: kill Firecracker without a snapshot, like an OOM kill or a host crash
                vm._kill()
                return {"state": vm.state()}
            if op in ("exec", "read", "write"):
                if vm.state() != "running":
                    raise FcdError("RuntimeError", f"sandbox {vm.slug} is not running ({vm.state()})")
                guest_req = {k: v for k, v in req.items() if k not in ("token", "conversation")}
                timeout = float(req.get("timeout_s", 60)) + 10 if op == "exec" else 30
                return vm.guest(guest_req, timeout)
        raise FcdError("ValueError", f"unknown op {op!r}")


class _Handler(socketserver.StreamRequestHandler):
    daemon: Daemon

    def handle(self) -> None:
        for line in self.rfile:
            try:
                resp = {"ok": True, **self.daemon.handle(json.loads(line))}
            except FcdError as exc:
                resp = {"ok": False, "error": exc.kind, "message": str(exc)}
            except Exception as exc:  # noqa: BLE001 - report to the client instead of dropping the connection
                log.exception("request failed")
                resp = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
            self.wfile.write(json.dumps(resp).encode() + b"\n")
            self.wfile.flush()


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=LISTEN[1])
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if os.geteuid() != 0 or not NETNS.exists():
        raise SystemExit(f"fcd runs as root (the jailer needs it) with {NETNS} present; see firecracker/setup-vm.sh")
    _Handler.daemon = Daemon(TOKEN_FILE.read_text().strip())
    with _Server((LISTEN[0], args.port), _Handler) as server:
        log.info("listening on %s:%s", LISTEN[0], args.port)
        server.serve_forever()


if __name__ == "__main__":
    main()
