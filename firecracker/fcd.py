"""fcd: the Firecracker sandbox daemon. Runs inside the Lima VM, as a systemd service.

One microVM per conversation. The agent's worker (on the Mac) sends JSON-line
requests over TCP to 127.0.0.1:7781, which Lima forwards into this VM. Commands
and file operations are relayed to the guest agent over vsock.

    hibernate(snapshot): pause, write a full memory snapshot, kill Firecracker
    ensure_running:      restore the snapshot (or cold-boot), then sync the guest clock

Python standard library only; Ubuntu's python3 is enough.
"""

import argparse
import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import shutil
import signal
import socket
import socketserver
import subprocess
import threading
import time
from pathlib import Path

OPT = Path("/opt/aoa-fc")
STATE = Path("/var/lib/aoa-fc")
FIRECRACKER = OPT / "bin" / "firecracker"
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
_SLUG = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")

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


class VM:
    def __init__(self, slug: str, directory: Path | None = None) -> None:
        if not _SLUG.fullmatch(slug) or slug in (".", ".."):
            raise FcdError("ValueError", f"bad conversation slug: {slug!r}")
        self.slug = slug
        self.dir = directory or STATE / "vms" / slug
        self.api_sock = self.dir / "api.sock"
        self.vsock = self.dir / "vsock.sock"
        self.data = self.dir / "data.ext4"
        self.snap_state = self.dir / "snapshot.vmstate"
        self.snap_mem = self.dir / "snapshot.mem"
        self.pid_file = self.dir / "fc.pid"
        self.rootfs_file = self.dir / "rootfs"  # which rootfs image this VM was created with
        self.log_file = self.dir / "firecracker.log"
        self._proc: subprocess.Popen | None = None

    # ---- state -------------------------------------------------------------

    def pid(self) -> int | None:
        try:
            pid = int(self.pid_file.read_text())
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except (FileNotFoundError, ValueError, ProcessLookupError):
            return None
        # Guard against PID reuse: the process must be Firecracker on our API socket.
        if b"firecracker" not in cmdline or str(self.api_sock).encode() not in cmdline:
            return None
        if Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].startswith("Z"):
            return None
        return pid

    def state(self) -> str | None:
        if self.pid() is not None:
            info = self._api("GET", "/")
            return {"Running": "running", "Paused": "paused"}.get(info.get("state"), "starting")
        if self.snap_state.exists() and self.snap_mem.exists():
            return "snapshotted"
        if self.data.exists():
            return "stopped"
        return None

    # ---- lifecycle ---------------------------------------------------------

    def ensure_running(self) -> dict:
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
            self._create(phases)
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
        if state == "running":
            self._api("PATCH", "/vm", {"state": "Paused"})
        paused_ms = _ms(start)
        tmp_state = self.snap_state.with_name(self.snap_state.name + ".tmp")
        tmp_mem = self.snap_mem.with_name(self.snap_mem.name + ".tmp")
        try:
            self._api(
                "PUT",
                "/snapshot/create",
                {"snapshot_type": "Full", "snapshot_path": str(tmp_state), "mem_file_path": str(tmp_mem)},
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

    def _create(self, phases: dict) -> None:
        """New VM: clone the booted template snapshot if there is one, else cold-boot."""
        template = Template.current()
        if template.ready():
            t = time.perf_counter()
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self.data.with_name(self.data.name + ".tmp")
            subprocess.run(["cp", "--sparse=always", str(template.vm.data), str(tmp)], check=True)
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
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.data.with_suffix(".tmp")
        with open(tmp, "wb") as f:
            f.truncate(DATA_DISK_BYTES)
        subprocess.run(["mkfs.ext4", "-q", "-F", "-L", "aoa-data", str(tmp)], check=True, capture_output=True)
        os.replace(tmp, self.data)
        self.rootfs_file.write_text(str(ROOTFS.resolve()))

    def _config(self) -> dict:
        rootfs = self.rootfs_file.read_text().strip() if self.rootfs_file.exists() else str(ROOTFS.resolve())
        return {
            "boot-source": {"kernel_image_path": str(KERNEL), "boot_args": BOOT_ARGS},
            # The VM's own files are relative to its directory (Firecracker's cwd). Snapshots
            # record these paths, so a template snapshot restored in another VM's directory
            # opens that VM's disk and vsock socket.
            "drives": [
                {"drive_id": "rootfs", "path_on_host": rootfs, "is_root_device": True, "is_read_only": True},
                {"drive_id": "data", "path_on_host": self.data.name, "is_root_device": False, "is_read_only": False},
            ],
            "machine-config": {"vcpu_count": VCPUS, "mem_size_mib": MEM_MIB},
            "vsock": {"guest_cid": GUEST_CID, "uds_path": self.vsock.name},
            # No "network-interfaces": the guest has only loopback.
        }

    def _spawn(self, config: dict | None) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        for path in (self.api_sock, self.vsock):
            path.unlink(missing_ok=True)
        argv = [str(FIRECRACKER), "--api-sock", str(self.api_sock), "--id", re.sub(r"[^a-zA-Z0-9-]", "-", self.slug)[:60]]
        if config is not None:
            config_path = self.dir / "vm_config.json"
            config_path.write_text(json.dumps(config, indent=2))
            argv += ["--config-file", str(config_path)]
        with open(self.log_file, "wb") as logf:
            self._proc = subprocess.Popen(
                argv,
                cwd=self.dir,
                stdin=subprocess.DEVNULL,
                stdout=logf,
                stderr=subprocess.STDOUT,
                start_new_session=True,  # survives a daemon restart (the unit uses KillMode=process)
                env={"PATH": "/usr/bin:/bin"},
            )
        self.pid_file.write_text(str(self._proc.pid))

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
        self._api(
            "PUT",
            "/snapshot/load",
            {
                "snapshot_path": str(state_file),
                "mem_backend": {"backend_type": "File", "backend_path": str(mem_file)},
                "resume_vm": True,
            },
            timeout=60,
        )
        phases["load_ms"] = _ms(t)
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
            "config": probe._config(),  # VM-relative paths, so this is the same for every VM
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
                return vm.ensure_running()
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
    _Handler.daemon = Daemon(TOKEN_FILE.read_text().strip())
    with _Server((LISTEN[0], args.port), _Handler) as server:
        log.info("listening on %s:%s", LISTEN[0], args.port)
        server.serve_forever()


if __name__ == "__main__":
    main()
