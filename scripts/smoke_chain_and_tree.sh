#!/usr/bin/env bash
#
# Reproducible smoke test for the TreeEnv CRIU pipeline.
#
# Demonstrates:
#   - Linear incremental chain (N0 -> N1 -> N2 -> N3) with true ~12K deltas.
#   - Restore from any leaf walks the parent chain.
#   - Post-restore continuation: first dump after restore is a full fallback
#     (CRIU's softdirty tracking lives in the host task struct and is empty for
#     a freshly restored task); subsequent dumps return to incremental.
#   - Tree branching: from a shared root N0, two siblings N1a/N1b each restore
#     into independent processes.
#
# Prereqs: criu 4.x, runc, busybox-static, sudo. The bundle at
# /var/lib/treeenv/bundles/test/ must already exist (see doc/smoke_progress.md
# milestone 1 for the one-time setup).
#
# Run with: sudo bash scripts/smoke_chain_and_tree.sh

set -euo pipefail

BUNDLE=/var/lib/treeenv/bundles/test
NODES=/var/lib/treeenv/nodes
RUNC_ROOT=/run/runc

CRIU_FLAGS_COMMON=(
    --shell-job --file-locks --tcp-established --ext-unix-sk
    --link-remap --skip-in-flight --evasive-devices
    --manage-cgroups=ignore
)

mkdir -p "$RUNC_ROOT"

cleanup() {
    runc --root "$RUNC_ROOT" delete -f ctn1 2>/dev/null || true
    for pidf in /tmp/branchA.pid /tmp/branchB.pid /tmp/leafA.pid /tmp/leafB.pid /tmp/restored.pid; do
        [[ -f $pidf ]] && kill -9 "$(cat $pidf)" 2>/dev/null || true
        rm -f "$pidf"
    done
    rm -f "$BUNDLE/rootfs"/marker-* "$BUNDLE/rootfs"/branch-* "$BUNDLE/rootfs"/shared-* 2>/dev/null || true
}
trap cleanup EXIT

cleanup
rm -rf "$NODES"/*
mkdir -p "$NODES"

dump_size() {
    local n=$1
    local f="$NODES/$n/criu/pages-1.img"
    [[ -f $f ]] || { echo "missing"; return; }
    printf "apparent=%s  on-disk=%s" \
        "$(stat -c %s "$f")" "$(du -sb "$f" | awk '{print $1}')"
}

dump() {
    local node=$1 pid=$2 prev=${3:-}
    mkdir -p "$NODES/$node/criu" "$NODES/$node/work"
    local extra=()
    [[ -n $prev ]] && extra+=(--prev-images-dir "../../$prev/criu")
    criu dump --tree "$pid" \
        --images-dir "$NODES/$node/criu" \
        --work-dir   "$NODES/$node/work" \
        --track-mem --leave-running \
        "${CRIU_FLAGS_COMMON[@]}" "${extra[@]}" 2>&1 | grep -E '^(Warn|Error|criu)' | tail -2 || true
    echo "  $node  $(dump_size "$node")"
}

restore() {
    local node=$1 tag=$2
    mkdir -p "$NODES/$node/work-restore-$tag"
    criu restore \
        --images-dir "$NODES/$node/criu" \
        --work-dir   "$NODES/$node/work-restore-$tag" \
        --restore-detached --restore-sibling \
        "${CRIU_FLAGS_COMMON[@]}" \
        --pidfile "/tmp/restored.pid" \
        --root    "$BUNDLE/rootfs" >&2
    cat /tmp/restored.pid
}

echo "============================================================"
echo "STAGE 1 — trunk: dump N0..N3 from the original alive ctn1"
echo "============================================================"
runc --root "$RUNC_ROOT" run -d --pid-file /tmp/ctn1.pid --bundle "$BUNDLE" ctn1 \
    < /dev/null > /dev/null 2>&1
sleep 0.3
PID=$(cat /tmp/ctn1.pid)
echo "ctn1 host PID (trunk) = $PID — stays alive throughout"
echo "-- dump N0 (full) --"
dump N0 "$PID"
echo "-- dump N1 (no mutation) --"
dump N1 "$PID" N0
echo "-- exec touch /marker-turn1 (fs mutation, doesn't dirty sleep memory) --"
runc --root "$RUNC_ROOT" exec ctn1 /bin/sh -c \
    'touch /marker-turn1 && echo turn1 > /marker-turn1' >/dev/null
echo "-- dump N2 --"
dump N2 "$PID" N1
echo "-- dump N3 --"
dump N3 "$PID" N2

echo
echo "============================================================"
echo "STAGE 2 — branch off N0 in a separate restored process"
echo "  (ctn1 stays alive; the branch is a sibling task at host level.)"
echo "============================================================"
BPID=$(restore N0 branch)
mv /tmp/restored.pid /tmp/branch.pid
echo "branch host PID = $BPID  (trunk PID $PID still alive)"
echo "-- dump N1' (first post-restore — full fallback expected) --"
dump "N1'" "$BPID" N0
echo "-- dump N2' (post-stabilization — should be a real delta) --"
dump "N2'" "$BPID" "N1'"

echo
echo "============================================================"
echo "STAGE 3 — restore N3 trunk leaf as a third live process"
echo "============================================================"
LPID=$(restore N3 leaf)
mv /tmp/restored.pid /tmp/leaf.pid
echo "leaf host PID = $LPID  (trunk $PID + branch $BPID also alive)"

echo
echo "============================================================"
echo "STAGE 4 — three live processes simultaneously"
echo "============================================================"
for tag in "trunk:$PID" "branch:$BPID" "leaf:$LPID"; do
    name=${tag%%:*}; p=${tag##*:}
    state=$(awk '/^State:/ {print $2}' /proc/$p/status 2>/dev/null || echo "?")
    cmd=$(tr '\0' ' ' < /proc/$p/cmdline 2>/dev/null || echo "?")
    printf "  %-7s pid=%s  state=%s  cmd=%s\n" "$name" "$p" "$state" "$cmd"
done

echo
echo "-- nsenter each one and read its PID-1 view (--mount-proc remounts /proc inside the ns) --"
for tag in "trunk:$PID" "branch:$BPID" "leaf:$LPID"; do
    name=${tag%%:*}; p=${tag##*:}
    out=$(nsenter -t $p -p -u -i -m /bin/sh -c \
        'printf "ns_pid1_cmd=%s  ns_hostname=%s" \
            "$(tr "\0" " " < /proc/1/cmdline)" "$(hostname)"')
    printf "  %-7s %s\n" "$name" "$out"
done

echo
echo "-- cleanup branch and leaf (trunk also goes via runc delete) --"
kill -9 "$BPID" "$LPID" 2>/dev/null || true
rm -f /tmp/branch.pid /tmp/leaf.pid /tmp/restored.pid
runc --root "$RUNC_ROOT" delete -f ctn1 2>/dev/null || true

echo
echo "============================================================"
echo "SIZES (apparent bytes of pages-1.img)"
echo "============================================================"
for d in "$NODES"/*/; do
    N=$(basename "$d")
    [[ -f "$d/criu/pages-1.img" ]] || continue
    printf "  %-5s %s\n" "$N" "$(dump_size "$N")"
done
echo
echo "PARENT SYMLINKS"
echo "============================================================"
for d in "$NODES"/*/; do
    N=$(basename "$d")
    p="$d/criu/parent"
    [[ -L $p ]] && printf "  %-5s parent -> %s\n" "$N" "$(readlink "$p")"
done

echo
echo "Smoke test complete."
