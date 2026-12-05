#!/usr/bin/env bash
# Set up the Firecracker sandbox backend. Run on the Mac from anywhere:
#
#     firecracker/setup.sh
#
# 1. creates (or starts) the Lima VM `aoa-fc` from firecracker/lima.yaml
# 2. exports the sandbox image (python:3.12-slim, the DockerSandbox image) as the microVM rootfs
# 3. copies the guest agent, the daemon, and a fresh auth token into the VM
# 4. runs firecracker/setup-vm.sh in the VM: downloads Firecracker and a guest kernel,
#    builds the rootfs, and installs the `aoa-fcd` systemd service
#
# Safe to rerun. Needs Lima, Docker (OrbStack), and network access from the VM.
set -euo pipefail

VM=${AOA_FC_VM:-aoa-fc}
IMAGE=${AOA_FC_IMAGE:-python:3.12-slim}
REPO=$(cd "$(dirname "$0")/.." && pwd)
OUT="$REPO/data/firecracker"
mkdir -p "$OUT"

if ! limactl list -q | grep -qx "$VM"; then
    limactl start --name "$VM" --tty=false "$REPO/firecracker/lima.yaml"
elif [ "$(limactl list --format '{{.Status}}' "$VM")" != "Running" ]; then
    limactl start --tty=false "$VM"
fi

# The worker reads this token to talk to the daemon; nothing else is shared with the VM.
if [ ! -s "$OUT/token" ]; then
    (umask 077 && openssl rand -hex 24 > "$OUT/token")
fi

docker image inspect "$IMAGE" >/dev/null 2>&1 || docker pull --platform linux/arm64 "$IMAGE"
DIGEST=$(docker image inspect --format '{{index .RepoDigests 0}}' "$IMAGE" 2>/dev/null || echo "$IMAGE")
cid=$(docker create --platform linux/arm64 "$IMAGE" true)
docker export "$cid" -o "$OUT/rootfs.tar"
docker rm "$cid" >/dev/null

limactl shell "$VM" -- rm -rf /tmp/aoa-fc-setup
limactl shell "$VM" -- mkdir -p /tmp/aoa-fc-setup
limactl copy "$OUT/rootfs.tar" "$OUT/token" \
    "$REPO/firecracker/fcd.py" "$REPO/firecracker/setup-vm.sh" \
    "$REPO/firecracker/guest/aoa-init" "$REPO/firecracker/guest/aoa_guest.py" \
    "$VM:/tmp/aoa-fc-setup/"
limactl shell "$VM" -- sudo bash /tmp/aoa-fc-setup/setup-vm.sh "$DIGEST"
limactl shell "$VM" -- rm -rf /tmp/aoa-fc-setup
rm -f "$OUT/rootfs.tar"

# Boot and snapshot the template VM now, so the first conversation doesn't pay for it.
# Lima needs a moment to forward the daemon's port after a restart.
python3 - "$OUT/token" <<'PY'
import json, socket, sys, time
token = open(sys.argv[1]).read().strip()
for _ in range(60):
    try:
        with socket.create_connection(("127.0.0.1", 7781), timeout=120) as s:
            s.sendall(json.dumps({"token": token, "op": "template"}).encode() + b"\n")
            print("template:", json.loads(s.makefile().readline()))
            break
    except OSError:
        time.sleep(0.5)
else:
    sys.exit("daemon not reachable on 127.0.0.1:7781")
PY
echo "Firecracker backend ready: uv run agent worker --once --sandbox firecracker"
