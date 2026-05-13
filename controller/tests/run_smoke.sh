#!/usr/bin/env bash
# End-to-end smoke against a running controller at http://127.0.0.1:8000.
# Demonstrates: AEnv create / MCP exec_shell / TreeEnv snapshot+branch / tree
# inspection / cleanup.

set -euo pipefail

BASE=${BASE:-http://127.0.0.1:8000}
BUNDLE=${BUNDLE:-/var/lib/treeenv/bundles/test}

j() { python -m json.tool; }
post() { curl -fsS -H 'Content-Type: application/json' -d "$2" "$BASE$1"; }
get()  { curl -fsS "$BASE$1"; }
del()  { curl -fsS -X DELETE "$BASE$1"; }

mcp_call() {
    local env=$1 tool=$2 args=$3
    post "/env-instance/$env/mcp" \
        "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"$tool\",\"arguments\":$args}}"
}

echo "============================================================"
echo "STAGE 1 — fresh trunk env-instance + 3 turns"
echo "============================================================"
TRUNK=$(post /env-instance "{\"bundle_path\":\"$BUNDLE\"}")
echo "create_env: $TRUNK"
TRUNK_ID=$(echo "$TRUNK" | python -c "import json,sys; print(json.load(sys.stdin)['env_id'])")
ROOT_SNAP=$(echo "$TRUNK" | python -c "import json,sys; print(json.load(sys.stdin)['root_snapshot_id'])")
echo "  trunk env_id=$TRUNK_ID  root_snapshot=$ROOT_SNAP"

for i in 1 2 3; do
    out=$(mcp_call "$TRUNK_ID" exec_shell "{\"command\":\"echo turn-$i\"}")
    echo "  turn $i exec_shell: $(echo "$out" | python -c "
import json,sys
r=json.load(sys.stdin)['result']
print(f\"snap={r['snapshot_id']} exit={r['exit_code']} bytes={r['dump_bytes']} exec={r['timings']['exec_ms']:.0f}ms ckpt={r['timings']['checkpoint_ms']:.0f}ms\")")"
done

echo
echo "============================================================"
echo "STAGE 2 — branch from the root snapshot"
echo "============================================================"
BRANCH=$(post /env-instance "{\"from_snapshot\":\"$ROOT_SNAP\"}")
echo "branch create_env: $BRANCH"
BRANCH_ID=$(echo "$BRANCH" | python -c "import json,sys; print(json.load(sys.stdin)['env_id'])")
echo "  branch env_id=$BRANCH_ID  (branched from $ROOT_SNAP)"

for i in 1 2; do
    out=$(mcp_call "$BRANCH_ID" exec_shell "{\"command\":\"echo branch-turn-$i\"}")
    echo "  branch turn $i: $(echo "$out" | python -c "
import json,sys
r=json.load(sys.stdin)['result']
print(f\"snap={r['snapshot_id']} bytes={r['dump_bytes']} exec={r['timings']['exec_ms']:.0f}ms ckpt={r['timings']['checkpoint_ms']:.0f}ms\")")"
done

echo
echo "============================================================"
echo "STAGE 3 — tree inspection"
echo "============================================================"
get /tree | python -c "
import json,sys
t=json.load(sys.stdin)
print(f'env_instances ({len(t[\"env_instances\"])}):')
for e in t['env_instances']:
    print(f'  {e[\"id\"]} branched_from={e[\"branched_from\"]}')
print(f'snapshots ({len(t[\"snapshots\"])}):')
for s in t['snapshots']:
    pid=s['parent_id'] or '-'
    print(f'  {s[\"id\"]:<22} parent={pid:<22} env={s[\"env_id\"]} kind={s[\"kind\"]:<4} bytes={s[\"dump_bytes\"]}')
print(f'live ({len(t[\"live\"])}):')
for l in t['live']:
    print(f'  {l[\"env_id\"]} pid={l[\"host_pid\"]} leaf={l[\"leaf_snapshot_id\"]} runc={l[\"runc_id\"]}')
"

echo
echo "============================================================"
echo "STAGE 4 — health and teardown"
echo "============================================================"
for id in "$TRUNK_ID" "$BRANCH_ID"; do
    h=$(get "/env-instance/$id/health")
    echo "  health $id: $h"
done
echo "-- delete --"
for id in "$TRUNK_ID" "$BRANCH_ID"; do
    del "/env-instance/$id" && echo "  deleted $id"
done
echo "-- final tree --"
get /tree | python -c "
import json,sys; t=json.load(sys.stdin)
print(f'  remaining: envs={len(t[\"env_instances\"])} snaps={len(t[\"snapshots\"])} live={len(t[\"live\"])}')
"
