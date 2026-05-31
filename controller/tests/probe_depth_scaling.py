"""Chain-depth scaling experiment: does switch/restore get slower as the
incremental chain deepens (depth 1..120) or as per-turn deltas grow?

Builds one env, advances it N turns with auto_snapshot=True (each a small
incremental delta -> chain depth grows), recording per-turn dump time/bytes.
Then restores from snapshots at increasing depth, measuring CRIU restore_ms
(isolates the chain-walk cost from FS provisioning). Finally a delta-size
sweep: turns that dirty increasing amounts, to see dump/restore vs delta.
"""
import os, statistics, time
import httpx

BASE = "http://127.0.0.1:8000"; BUNDLE = "/var/lib/treeenv/bundles/test"
NODES = "/var/lib/treeenv/nodes"
c = httpx.Client(timeout=600)


def mcp(env, code, auto):
    r = c.post(f"{BASE}/env-instance/{env}/mcp", json={"jsonrpc": "2.0", "id": 1,
        "method": "tools/call", "params": {"name": "exec_python",
        "arguments": {"code": code, "timeout": 120, "auto_snapshot": auto}}}).json()
    return r["result"]


def restore_ms(snap, n=3):
    criu, rt = [], []
    for _ in range(n):
        t0 = time.monotonic()
        r = c.post(f"{BASE}/v1/restore", json={"snapshot_id": snap}).json()
        rt.append((time.monotonic() - t0) * 1000)
        criu.append(r["restore_ms"])
        c.delete(f"{BASE}/env-instance/{r['env_id']}")
    return statistics.mean(criu), statistics.mean(rt)


print("=" * 72)
print("DEPTH SCALING: build a 120-deep chain, small per-turn delta")
print("=" * 72)
be = c.post(f"{BASE}/env-instance", json={"bundle_path": BUNDLE}).json()["env_id"]
mcp(be, "W=bytearray(120*1024*1024)\n"
        "for o in range(0,len(W),4096): W[o]=o&0xFF\n"
        "import hashlib; D={i:hashlib.sha1(str(i).encode()).hexdigest() for i in range(300_000)}\n"
        "N=0", auto=False)

DEPTH = 120
snaps = []
dump_ms, dump_kb = [], []
for i in range(1, DEPTH + 1):
    # small delta: touch ~256 KB of the buffer + a few dict entries + counter
    res = mcp(be, "N+=1\n"
                  "base=(N*262144)%len(W)\n"
                  "W[base:base+262144]=bytes(262144)\n"
                  "for j in range(N*10, N*10+50): D[j%300000]=str(N)", auto=True)
    snaps.append(res["snapshot_id"])
    dump_ms.append(res["timings"]["checkpoint_ms"])
    p = f"{NODES}/{res['snapshot_id']}/criu/pages-1.img"
    dump_kb.append(os.path.getsize(p)/1024 if os.path.exists(p) else 0)
c.delete(f"{BASE}/env-instance/{be}")

# per-turn dump shouldn't grow with depth (softdirty vs one parent)
def band(xs, lo, hi): return statistics.mean(xs[lo:hi])
print(f"\n  per-turn DUMP time  (should be flat):")
print(f"    turns 1-10:   {band(dump_ms,0,10):.1f} ms,  {band(dump_kb,0,10):.0f} KB")
print(f"    turns 55-65:  {band(dump_ms,54,64):.1f} ms,  {band(dump_kb,54,64):.0f} KB")
print(f"    turns 110-120:{band(dump_ms,109,120):.1f} ms,  {band(dump_kb,109,120):.0f} KB")

print(f"\n  RESTORE time vs chain depth (CRIU restore_ms | round-trip):")
for d in [1, 5, 10, 25, 50, 75, 100, 120]:
    criu, rt = restore_ms(snaps[d-1])
    print(f"    depth {d:3d}:  restore_ms={criu:6.1f}   round-trip={rt:6.1f} ms")

print()
print("=" * 72)
print("DELTA-SIZE SWEEP: each turn dirties more (depth held ~constant)")
print("=" * 72)
be = c.post(f"{BASE}/env-instance", json={"bundle_path": BUNDLE}).json()["env_id"]
mcp(be, "W=bytearray(200*1024*1024)\n"
        "for o in range(0,len(W),4096): W[o]=o&0xFF\nN=0", auto=False)
root = c.post(f"{BASE}/env-instance/{be}/snapshot").json()["snapshot_id"]
for mb in [1, 4, 16, 64, 128]:
    res = mcp(be, f"W[0:{mb}*1024*1024]=bytes({mb}*1024*1024)", auto=True)
    p = f"{NODES}/{res['snapshot_id']}/criu/pages-1.img"
    sz = os.path.getsize(p)/1024/1024 if os.path.exists(p) else 0
    criu, rt = restore_ms(res["snapshot_id"], n=2)
    print(f"  touched {mb:3d} MB -> dump={res['timings']['checkpoint_ms']:6.1f} ms "
          f"({sz:5.1f} MB image)   restore_ms={criu:6.1f} ms")
c.delete(f"{BASE}/env-instance/{be}")
print("\nDONE")
