"""Warm-pool test (/v1/pool_step): A<->B ping-pong.

With warm_slots>=2 both rollouts stay resident -> every switch-back is a
~1ms warm route (no CRIU). With warm_slots=1 each switch evicts the other
(dump) and restores the target from disk (~RSS-bound) -> we verify state
SURVIVES the evict->restore round-trip. Set TREEENV_WARM_SLOTS to control.

Must run as root. Controller at 127.0.0.1:8000.
"""
from __future__ import annotations
import binascii, os, statistics, sys, time
import httpx

BASE = "http://127.0.0.1:8000"; BUNDLE = "/var/lib/treeenv/bundles/test"
c = httpx.Client(timeout=300)


def pool_step(rid, code, base=None):
    body = {"rollout_id": rid, "bundle_path": BUNDLE,
            "tool": {"name": "exec_python", "arguments": {"code": code}},
            "auto_snapshot": False}
    if base: body["base_snapshot"] = base
    return c.post(f"{BASE}/v1/pool_step", json=body).json()


def main() -> int:
    slots = int(os.environ.get("TREEENV_WARM_SLOTS", "8"))
    print(f"=== warm-pool A<->B ping-pong (warm_slots={slots}) ===")
    # heavy-ish base so a cold restore is clearly slow
    be = c.post(f"{BASE}/env-instance", json={"bundle_path": BUNDLE}).json()["env_id"]
    c.post(f"{BASE}/env-instance/{be}/mcp", json={"jsonrpc":"2.0","id":1,"method":"tools/call",
        "params":{"name":"exec_python","arguments":{"code":
        "W=bytearray(200*1024*1024)\nfor o in range(0,len(W),4096): W[o]=o&0xFF\nN=0\nSID='?'",
        "auto_snapshot":False}}})
    base = c.post(f"{BASE}/env-instance/{be}/snapshot").json()["snapshot_id"]
    c.delete(f"{BASE}/env-instance/{be}")

    # unique rollout ids per run (rollouts persist in the controller, so
    # re-runs must not collide)
    sfx = binascii.hexlify(os.urandom(3)).decode()
    RA, RB = f"A-{sfx}", f"B-{sfx}"
    tag = {RA: "A", RB: "B"}
    pool_step(RA, "SID='A'", base=base)
    pool_step(RB, "SID='B'", base=base)

    statuses, act = [], []
    for rid in [RA, RB, RA, RB, RA, RB, RA, RB]:
        t0 = time.monotonic()
        r = pool_step(rid, "N+=1\nimport sys; sys.stdout.write('%s:%d'%(SID,N))")
        rt = (time.monotonic()-t0)*1000
        statuses.append(r["status"]); act.append(r["activate_ms"])
        assert r["result"]["stdout"].startswith(tag[rid]+":"), \
            f"WRONG ENV: {r['result']['stdout']!r} for {tag[rid]}"
        print(f"  step {tag[rid]}: {r['result']['stdout']:>6s}  status={r['status']:12s} "
              f"activate={r['activate_ms']:6.1f} exec={r['exec_ms']:4.1f} rt={rt:6.1f}ms")

    # final state check: each rollout kept its own counter (4 increments each)
    fa = pool_step(RA,"import sys; sys.stdout.write('%s:%d'%(SID,N))")["result"]["stdout"]
    fb = pool_step(RB,"import sys; sys.stdout.write('%s:%d'%(SID,N))")["result"]["stdout"]
    print(f"\n  final: A={fa!r} B={fb!r}")
    # A appeared 4 times in schedule + init(0)+final-read; counter counts the 4 N+=1 plus this read's...
    # each pool_step with N+=1 increments; A had 4 in schedule -> N=4 (the final read doesn't ++)
    assert fa=="A:4" and fb=="B:4", f"state wrong/contaminated: A={fa} B={fb}"
    print("  OK  per-rollout state independent and preserved")

    # Infer the mode from observed behavior (sudo strips our env var, so we
    # can't read the controller's warm_slots directly).
    hits = statuses.count("warm_hit")
    colds = statuses.count("cold_restore")
    print(f"\n  warm_hits={hits}/{len(statuses)} cold_restores={colds}  activate: "
          f"mean={statistics.mean(act):.1f} p50={sorted(act)[len(act)//2]:.1f} max={max(act):.1f} ms")
    if hits == len(statuses):
        print(f"  => both rollouts resident (warm_slots>={2}); every switch-back a ~"
              f"{statistics.mean(act):.0f}ms route (no CRIU)")
    elif colds > 0:
        print(f"  => pool too small: each hop evicted+restored (~{statistics.mean(act):.0f}ms); "
              f"STATE SURVIVED the evict->restore round-trip (A:4 B:4 verified above)")
    print("\n=== PASS ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
