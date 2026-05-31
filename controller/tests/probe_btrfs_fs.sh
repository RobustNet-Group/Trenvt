#!/usr/bin/env bash
# Gate: runc + CRIU dump/restore on a btrfs-SUBVOLUME rootfs (plain dir to
# CRIU, CoW per branch), with cross-branch write isolation.
set +e
POOL_IMG=/var/lib/treeenv/fspool.img
POOL=/mnt/treeenv-btrfs
BASE_RO=/var/lib/treeenv/bundles/test/rootfs
CFG=/var/lib/treeenv/bundles/test/config.json

cleanup() {
  runc --root /run/runc delete -f envA 2>/dev/null
  for s in $POOL/envs/A/rootfs $POOL/envs/B/rootfs $POOL/base; do btrfs subvolume delete "$s" 2>/dev/null; done
  umount $POOL 2>/dev/null; rm -f $POOL_IMG; rmdir $POOL 2>/dev/null
}
cleanup

echo "=== pool + base subvol ==="
truncate -s 4G $POOL_IMG; mkfs.btrfs -q $POOL_IMG; mkdir -p $POOL; mount -o loop $POOL_IMG $POOL || { echo POOLFAIL; exit 1; }
btrfs subvolume create $POOL/base >/dev/null
cp -a $BASE_RO/. $POOL/base/
mkdir -p $POOL/envs/A $POOL/envs/B

echo "=== env A: snapshot base -> A/rootfs, runc run ==="
btrfs subvolume snapshot $POOL/base $POOL/envs/A/rootfs >/dev/null
cp $CFG $POOL/envs/A/config.json
cd $POOL/envs/A && runc --root /run/runc run -d --pid-file pid envA </dev/null >/dev/null 2>&1
[ $? -ne 0 ] && { echo "RUNC FAILED"; cd $POOL/envs/A && runc --root /run/runc run -d --pid-file pid envA 2>&1|tail; exit 1; }
PA=$(cat $POOL/envs/A/pid); echo "envA pid=$PA"; sleep 0.6

echo "=== A writes a marker (-> A subvol only) ==="
nsenter -t $PA -m -p -- /bin/sh -c 'echo ISO_A > /root/branch_marker.txt'
echo "A subvol has marker: $(cat $POOL/envs/A/rootfs/root/branch_marker.txt 2>&1)"

echo "=== CRIU dump envA (btrfs-subvol root, plain --root) ==="
mkdir -p $POOL/envs/A/crd $POOL/envs/A/cwd $POOL/envs/A/rwd
  criu dump --tree $PA --images-dir $POOL/envs/A/crd --work-dir $POOL/envs/A/cwd \
  --track-mem --leave-running --shell-job --file-locks --tcp-established \
  --ext-unix-sk --link-remap --skip-in-flight --evasive-devices --manage-cgroups=ignore
echo "DUMP rc=$?"; tail -4 $POOL/envs/A/cwd/dump.log 2>/dev/null

echo "=== kill A, CRIU restore from A images into A/rootfs ==="
kill -9 $PA 2>/dev/null; runc --root /run/runc delete -f envA 2>/dev/null; sleep 0.3
criu restore --images-dir $POOL/envs/A/crd --work-dir $POOL/envs/A/rwd --restore-detached --restore-sibling \
  --shell-job --file-locks --tcp-established --ext-unix-sk --link-remap --skip-in-flight \
  --evasive-devices --manage-cgroups=ignore --pidfile $POOL/envs/A/pid2 --root $POOL/envs/A/rootfs
echo "RESTORE rc=$?"; tail -4 $POOL/envs/A/rwd/restore.log 2>/dev/null
PA2=$(cat $POOL/envs/A/pid2 2>/dev/null); echo "restored A pid=$PA2"
[ -n "$PA2" ] && { sleep 0.3; echo "restored A sees its marker: $(nsenter -t $PA2 -m -p -- /bin/sh -c 'cat /root/branch_marker.txt' 2>&1)"; }

echo "=== env B: fresh snapshot of base -> isolation check ==="
btrfs subvolume snapshot $POOL/base $POOL/envs/B/rootfs >/dev/null
echo "B subvol sees A's marker? $(cat $POOL/envs/B/rootfs/root/branch_marker.txt 2>&1 | grep -q ISO_A && echo YES-BAD || echo NO-ISOLATED)"

echo "=== cleanup ==="
[ -n "$PA2" ] && kill -9 $PA2 2>/dev/null
cleanup
echo done
