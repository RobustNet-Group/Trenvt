"""Is dump_old on the switch critical path, or already hidden behind
restore_new (they run in parallel)? Compare a normal switch vs a switch
where the outgoing env's last turn was write-heavy."""
import time, httpx
BASE="http://127.0.0.1:8000"; BUNDLE="/var/lib/treeenv/bundles/test"
c=httpx.Client(timeout=300)
def mcp(env,code,auto):
    return c.post(f"{BASE}/env-instance/{env}/mcp",json={"jsonrpc":"2.0","id":1,"method":"tools/call",
        "params":{"name":"exec_python","arguments":{"code":code,"timeout":180,"auto_snapshot":auto}}}).json()["result"]
# base: 200MB buffer so restore_new ~185ms
be=c.post(f"{BASE}/env-instance",json={"bundle_path":BUNDLE}).json()["env_id"]
mcp(be,"W=bytearray(200*1024*1024)\nfor o in range(0,len(W),4096): W[o]=o&0xFF",False)
base=c.post(f"{BASE}/env-instance/{be}/snapshot").json()["snapshot_id"]
c.delete(f"{BASE}/env-instance/{be}")

def switch_after(last_turn_code, label):
    A=c.post(f"{BASE}/v1/restore",json={"snapshot_id":base}).json()["env_id"]
    mcp(A,last_turn_code,False)   # leader-mode last turn (no dump yet)
    t0=time.monotonic()
    r=c.post(f"{BASE}/v1/switch",json={"from_env_id":A,"to_snapshot":base}).json()
    wall=(time.monotonic()-t0)*1000
    c.delete(f"{BASE}/env-instance/{r['new_env_id']}")
    print(f"  {label:28s} dump_old={r['dump_ms']:6.1f}  restore_new={r['restore_ms']:6.1f}  "
          f"parallel_wall={r['parallel_wall_ms']:6.1f}  http_rt={wall:6.1f} ms")

print("switch timings (dump_old || restore_new run concurrently):")
switch_after("x=1", "normal (tiny delta)")
switch_after("W[0:50*1024*1024]=bytes(50*1024*1024)", "write-heavy (50MB)")
switch_after("W[0:150*1024*1024]=bytes(150*1024*1024)", "write-heavy (150MB)")
switch_after("W[0:200*1024*1024]=bytes(200*1024*1024)", "write-ALL (200MB=full RSS)")
