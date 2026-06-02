"""What counts as a "touch" for the incremental delta? Read vs write,
flat-buffer vs Python-object-graph, and write-heavy worst case.
For each variant: restore a fixed base, run the variant (auto_snapshot),
measure the resulting delta image + dump time, then restore that node and
measure restore time (to show restore is ~RSS-bound regardless of delta)."""
import os, statistics, time
import httpx
BASE="http://127.0.0.1:8000"; BUNDLE="/var/lib/treeenv/bundles/test"; NODES="/var/lib/treeenv/nodes"
c=httpx.Client(timeout=300)
def mcp(env,code,auto):
    return c.post(f"{BASE}/env-instance/{env}/mcp",json={"jsonrpc":"2.0","id":1,"method":"tools/call",
        "params":{"name":"exec_python","arguments":{"code":code,"timeout":180,"auto_snapshot":auto}}}).json()["result"]
def pages_mb(sid):
    p=f"{NODES}/{sid}/criu/pages-1.img"; return os.path.getsize(p)/1048576 if os.path.exists(p) else 0

# base: 200MB flat buffer + 1M-entry object graph
be=c.post(f"{BASE}/env-instance",json={"bundle_path":BUNDLE}).json()["env_id"]
mcp(be,"W=bytearray(200*1024*1024)\nfor o in range(0,len(W),4096): W[o]=o&0xFF\n"
       "import hashlib\nD={i:hashlib.sha1(str(i).encode()).hexdigest() for i in range(1_000_000)}\n"
       "import gc; gc.collect()",False)
base=c.post(f"{BASE}/env-instance/{be}/snapshot").json()["snapshot_id"]
c.delete(f"{BASE}/env-instance/{be}")
print(f"base RSS image = {pages_mb(base):.0f} MB (200MB buffer + 1M-obj dict)\n")

VARIANTS={
 "READ flat buffer (sum every page)":
    "s=0\nfor o in range(0,len(W),4096): s+=W[o]",
 "READ object graph (iterate 1M dict values)":
    "s=0\nfor v in D.values(): s+=len(v)",
 "WRITE light (touch 1 MB of buffer)":
    "W[0:1024*1024]=bytes(1024*1024)",
 "WRITE heavy (rewrite 150 MB of buffer)":
    "W[0:150*1024*1024]=bytes(150*1024*1024)",
}
print(f"{'variant':45s} {'delta':>9s} {'dump_ms':>8s} {'restore_ms':>11s}")
for label,code in VARIANTS.items():
    eid=c.post(f"{BASE}/v1/restore",json={"snapshot_id":base}).json()["env_id"]
    r=mcp(eid,code,True)
    sid=r["snapshot_id"]; delta=pages_mb(sid); dms=r["timings"]["checkpoint_ms"]
    c.delete(f"{BASE}/env-instance/{eid}")
    # restore the resulting node, measure restore time
    t0=time.monotonic(); rr=c.post(f"{BASE}/v1/restore",json={"snapshot_id":sid}).json()
    rms=rr["restore_ms"]; c.delete(f"{BASE}/env-instance/{rr['env_id']}")
    print(f"{label:45s} {delta:6.1f}MB {dms:7.0f} {rms:10.0f}")
print("\nDONE")
