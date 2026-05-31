"""Concurrency sanity for the warm pool: fire many concurrent /v1/pool_step
across R rids with warm_slots < R, forcing evictions to interleave with
in-flight dispatches. Assert: no 500s / 'not live' errors (pinning prevents
use-after-evict) and each rollout's counter == its call count."""
import binascii, os, sys, collections
from concurrent.futures import ThreadPoolExecutor
import httpx
BASE="http://127.0.0.1:8000"; BUNDLE="/var/lib/treeenv/bundles/test"
c=httpx.Client(timeout=120)
be=c.post(f"{BASE}/env-instance",json={"bundle_path":BUNDLE}).json()["env_id"]
c.post(f"{BASE}/env-instance/{be}/mcp",json={"jsonrpc":"2.0","id":1,"method":"tools/call",
    "params":{"name":"exec_python","arguments":{"code":"N=0\nSID='?'","auto_snapshot":False}}})
base=c.post(f"{BASE}/env-instance/{be}/snapshot").json()["snapshot_id"]; c.delete(f"{BASE}/env-instance/{be}")
sfx=binascii.hexlify(os.urandom(3)).decode()
RIDS=[f"r{i}-{sfx}" for i in range(4)]
# init each rollout (sequential) so base_snapshot is set
for r in RIDS:
    c.post(f"{BASE}/v1/pool_step",json={"rollout_id":r,"base_snapshot":base,"bundle_path":BUNDLE,
        "tool":{"name":"exec_python","arguments":{"code":f"SID={r!r}"}},"auto_snapshot":False})
calls=collections.Counter()
errs=[]
def step(i):
    r=RIDS[i%len(RIDS)]; calls[r]+=1
    resp=c.post(f"{BASE}/v1/pool_step",json={"rollout_id":r,"bundle_path":BUNDLE,
        "tool":{"name":"exec_python","arguments":{"code":"N+=1\nimport sys; sys.stdout.write('%s:%d'%(SID,N))"}},
        "auto_snapshot":False})
    if resp.status_code!=200: errs.append((r,resp.status_code,resp.text[:120])); return
    out=resp.json().get("result",{}).get("stdout","")
    if not out.startswith(r): errs.append((r,"WRONGENV",out))
import threading
local=threading.local()
N=60
with ThreadPoolExecutor(max_workers=8) as ex:
    list(ex.map(step, range(N)))
# verify final counters
final={}
for r in RIDS:
    resp=c.post(f"{BASE}/v1/pool_step",json={"rollout_id":r,"bundle_path":BUNDLE,
        "tool":{"name":"exec_python","arguments":{"code":"import sys; sys.stdout.write('%s:%d'%(SID,N))"}},"auto_snapshot":False})
    final[r]=resp.json()["result"]["stdout"]
print(f"concurrent calls={N} workers=8 rids={len(RIDS)} warm_slots=2  errors={len(errs)}")
for e in errs[:5]: print("  ERR",e)
ok=True
for r in RIDS:
    exp=calls[r]; got=int(final[r].split(":")[1])
    mark="OK" if got==exp else "MISMATCH"
    if got!=exp: ok=False
    print(f"  {r}: calls={exp} final_N={got} {mark}")
print("RESULT:", "PASS" if (not errs and ok) else "FAIL")
