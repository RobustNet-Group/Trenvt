#!/usr/bin/env bash
# Build the OCI bundle that the TreeEnv controller drives.
#
# This sets up /var/lib/treeenv/bundles/test/ with:
#   - a busybox-static rootfs
#   - Python 3.12 + stdlib (copied from the host)
#   - /lib and /lib64 as symlinks into /usr/lib so the dynamic linker resolves
#   - the long-running Python sentinel at /root/sentinel.py
#   - an example AEnv-style env at /root/env/main.py
#   - a runc config.json suitable for our CRIU smoke and Mode-2 flow
#
# Run this once. Idempotent (re-running overwrites the files but doesn't
# break anything).
#
# Requires: sudo, busybox-static, python3.12 + stdlib on host, runc, criu.

set -euo pipefail

WORKSPACE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUNDLE_DIR=/var/lib/treeenv/bundles/test
ROOTFS=$BUNDLE_DIR/rootfs

echo "==> creating bundle dirs"
sudo mkdir -p "$ROOTFS"/{bin,usr/bin,usr/lib,usr/lib64,etc,proc,sys,dev,tmp,run,root,home}

echo "==> installing busybox + symlinks"
sudo cp /usr/bin/busybox "$ROOTFS/bin/busybox"
for t in sh sleep touch cat ls echo mkdir rm mount umount printenv pwd date true false; do
    sudo ln -sf busybox "$ROOTFS/bin/$t"
done

echo "==> installing /etc minimum"
echo "root:x:0:0:root:/root:/bin/sh" | sudo tee "$ROOTFS/etc/passwd" >/dev/null
echo "root:x:0:" | sudo tee "$ROOTFS/etc/group" >/dev/null
echo "treeenv-sandbox" | sudo tee "$ROOTFS/etc/hostname" >/dev/null

echo "==> installing Python 3.12 (binary + stdlib + linker)"
# Python binary
sudo cp /usr/bin/python3.12 "$ROOTFS/usr/bin/"
sudo ln -sf python3.12 "$ROOTFS/usr/bin/python3"
# Shared libs from `ldd /usr/bin/python3.12`
sudo mkdir -p "$ROOTFS/usr/lib/x86_64-linux-gnu"
for lib in libm.so.6 libz.so.1 libexpat.so.1 libc.so.6 libsqlite3.so.0; do
    sudo cp /lib/x86_64-linux-gnu/"$lib" "$ROOTFS/usr/lib/x86_64-linux-gnu/"
done
sudo cp /lib64/ld-linux-x86-64.so.2 "$ROOTFS/usr/lib64/"
# Standard library
sudo cp -rT /usr/lib/python3.12 "$ROOTFS/usr/lib/python3.12"

echo "==> setting up /lib and /lib64 as symlinks"
sudo rm -rf "$ROOTFS/lib" "$ROOTFS/lib64"
sudo ln -s usr/lib "$ROOTFS/lib"
sudo ln -s usr/lib64 "$ROOTFS/lib64"

echo "==> installing the sentinel + example env"
sudo cp "$WORKSPACE/bundle/sentinel.py" "$ROOTFS/root/sentinel.py"
sudo mkdir -p "$ROOTFS/root/env"
sudo cp "$WORKSPACE/bundle/env/main.py" "$ROOTFS/root/env/main.py"
sudo chmod +x "$ROOTFS/root/sentinel.py"

echo "==> installing config.json"
sudo cp "$WORKSPACE/bundle/config.json" "$BUNDLE_DIR/config.json"

echo "==> chown rootfs to root (needed for the in-container root user)"
sudo chown -R root:root "$ROOTFS" "$BUNDLE_DIR/config.json"

echo "==> verifying"
sudo "$ROOTFS/usr/bin/python3" -c 'import sys; print("python ok:", sys.version_info[:3])'

echo
echo "Bundle is ready at $BUNDLE_DIR"
echo "Next: scripts/run_controller.sh"
