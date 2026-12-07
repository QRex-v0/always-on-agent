#!/usr/bin/env bash
# Runs inside the Lima VM as root (via firecracker/setup.sh). Installs Firecracker and
# its jailer, the guest kernel, the rootfs, and the aoa-fcd service. Safe to rerun.
set -euo pipefail

SRC=/tmp/aoa-fc-setup
IMAGE_DIGEST=${1:-unknown}
FC_VERSION=v1.18.0
S3=https://s3.amazonaws.com/spec.ccfc.min
KERNEL_KEY=firecracker-ci/20261202-5d68cf7f7993-0/aarch64/vmlinux-6.1.188
OPT=/opt/aoa-fc
STATE=/var/lib/aoa-fc
NETNS=aoa-fc-vms

mkdir -p "$OPT/bin" "$OPT/jail" "$OPT/rootfs" /etc/aoa-fc "$STATE/vms"

if [ ! -x "$OPT/bin/firecracker-$FC_VERSION" ] || [ ! -x "$OPT/bin/jailer-$FC_VERSION" ]; then
    tmp=$(mktemp -d)
    curl -fsSL "https://github.com/firecracker-microvm/firecracker/releases/download/$FC_VERSION/firecracker-$FC_VERSION-aarch64.tgz" \
        | tar -xz -C "$tmp"
    for bin in firecracker jailer; do
        install -m 755 "$tmp/release-$FC_VERSION-aarch64/$bin-$FC_VERSION-aarch64" "$OPT/bin/$bin-$FC_VERSION"
    done
    rm -rf "$tmp"
fi
ln -sfn "firecracker-$FC_VERSION" "$OPT/bin/firecracker"
ln -sfn "jailer-$FC_VERSION" "$OPT/bin/jailer"
# The jailer names each VM's chroot and cgroup after the exec file, so it gets a copy
# under a fixed name (fcd.py JAIL_EXEC).
install -m 755 "$OPT/bin/firecracker-$FC_VERSION" "$OPT/jail/firecracker"

kernel=$(basename "$KERNEL_KEY")
if [ ! -s "$OPT/$kernel" ]; then
    curl -fsSL -o "$OPT/$kernel.tmp" "$S3/$KERNEL_KEY"
    mv "$OPT/$kernel.tmp" "$OPT/$kernel"
fi
ln -sfn "$kernel" "$OPT/vmlinux"

# Rootfs: the exported image plus the guest agent. Images are named by content hash and
# never overwritten, because a snapshotted VM must restore onto the exact rootfs it was
# created with (each VM records its rootfs path).
# The image digest, not the tar bytes: `docker export` output differs on every run.
hash=$( (echo "$IMAGE_DIGEST"; cat "$SRC/aoa-init" "$SRC/aoa_guest.py") | sha256sum | cut -c1-12)
rootfs="$OPT/rootfs/rootfs-$hash.ext4"
if [ ! -s "$rootfs" ]; then
    build=$(mktemp -d /var/tmp/aoa-rootfs.XXXX)
    tar -xf "$SRC/rootfs.tar" -C "$build"
    rm -f "$build/.dockerenv"
    install -D -m 755 "$SRC/aoa-init" "$build/sbin/aoa-init"
    install -D -m 644 "$SRC/aoa_guest.py" "$build/opt/aoa/aoa_guest.py"
    mkdir -p "$build/mnt/data" "$build/mnt/root" "$build/workspace"
    echo "$IMAGE_DIGEST" > "$build/opt/aoa/image"
    truncate -s 1G "$rootfs.tmp"
    mkfs.ext4 -q -F -L aoa-root -d "$build" "$rootfs.tmp"
    mv "$rootfs.tmp" "$rootfs"
    rm -rf "$build"
fi
ln -sfn "rootfs/rootfs-$hash.ext4" "$OPT/rootfs.ext4"
# Old rootfs images are kept while any VM was created with them (its snapshot needs them).
for image in "$OPT"/rootfs/rootfs-*.ext4; do
    [ "$image" = "$rootfs" ] && continue
    grep -qsxF "$image" "$STATE"/vms/*/rootfs || rm -f "$image"
done

# The daemon runs as root to start the jailer; each microVM runs as its own unprivileged
# UID in a chroot. Only root can read the token or the VMs' disks and snapshots.
install -m 600 -o root -g root "$SRC/token" /etc/aoa-fc/token
install -m 644 "$SRC/fcd.py" "$OPT/fcd.py"
chown root:root "$STATE" "$STATE/vms"
chmod 700 "$STATE"
# Before the jailer, Firecracker ran as the Lima user ($SUDO_USER). Those processes keep
# running across a daemon restart and can't be found by the new daemon: stop them. Their
# disks were synced after every command; fcd moves each one into a jail on first use.
if [ -n "${SUDO_USER:-}" ]; then
    pkill -KILL -x -u "$SUDO_USER" firecracker || true
fi

cat > /etc/systemd/system/aoa-fcd.service <<UNIT
[Unit]
Description=always-on-agent Firecracker sandbox daemon
After=network.target

[Service]
# Root, for the jailer (chroot, mknod, setuid, cgroups). Firecracker itself runs as a
# per-VM UID; the jailer gives it /dev/kvm and /dev/userfaultfd in its chroot.
User=root
# Nested virtualization makes every 4 KiB stage-2 mapping expensive; transparent huge
# pages for the VMs' anonymous memory make guest memory as fast as Docker's.
ExecStartPre=/bin/sh -c 'echo always > /sys/kernel/mm/transparent_hugepage/enabled; echo defer > /sys/kernel/mm/transparent_hugepage/defrag'
# The microVMs' network namespace: only a loopback device, left down. A process that
# escapes Firecracker can't reach the Lima VM, the Mac, the LAN, or the internet.
ExecStartPre=/bin/sh -c '[ -e /run/netns/$NETNS ] || ip netns add $NETNS'
ExecStart=/usr/bin/python3 $OPT/fcd.py
# microVMs keep running across a daemon restart; the daemon finds them again by pid file.
KillMode=process
Restart=on-failure

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable aoa-fcd >/dev/null 2>&1
systemctl restart aoa-fcd

echo "firecracker: $("$OPT/bin/firecracker" --version | head -1) (jailer $("$OPT/bin/jailer" --version | head -1))"
echo "kernel:      $kernel"
echo "rootfs:      $rootfs ($IMAGE_DIGEST)"
