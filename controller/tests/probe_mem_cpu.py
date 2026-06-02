"""Measure the per-rollout MEMORY and CPU footprint of TreeEnv envs, and test
the biggest non-eviction lever: cross-rollout page dedup.

Why: M32/M33 showed eviction policy is 2nd-order and the binding constraint is
RESIDENT MEMORY (M.R), not CPU (the sandbox is idle during the seconds-long
generation gap). So the real optimization frontier is R (per-rollout footprint)
and restore cost. Since all N rollouts branch from ONE base snapshot, their
resident pages are largely IDENTICAL -> KSM / CoW can merge them, turning M.R
into base + M.delta. This probe quantifies:

  1. per-env RSS and the shared(file-backed) vs private(anon) split (smaps_rollup)
  2. CPU duty cycle of an idle (between-turns) env  -> is CPU ever the constraint?
  3. cross-rollout dedup: restore M clones of one base, then enable KSM +
     PR_SET_MEMORY_MERGE in each env, and measure the drop in actual RAM (PSS).
"""
from __future__ import annotations
import argparse, subprocess, time
import httpx

BASE = "http://127.0.0.1:8000"; BUNDLE = "/var/lib/treeenv/bundles/test"
KSM = "/sys/kernel/mm/ksm"


def reset_controller(warm_slots=16):
    subprocess.run(["sudo", "pkill", "-9", "-f", "python -m treeenv.main"], check=False)
    subprocess.run(["sudo", "rm", "-rf", "/var/lib/treeenv/nodes", "/var/lib/treeenv/treeenv.db",
                    "/var/lib/treeenv/treeenv.db-wal", "/var/lib/treeenv/treeenv.db-shm",
                    "/tmp/treeenv-server.log"], check=False)
    subprocess.run(["sudo", "mkdir", "-p", "/var/lib/treeenv/nodes"], check=True)
    time.sleep(0.6)
    subprocess.Popen(["sudo", "bash", "-c",
        f"source /home/ubuntu/.venv/bin/activate && cd /workspace/controller && "
        f"TREEENV_WARM_SLOTS={warm_slots} nohup python -m treeenv.main "
        f"> /tmp/treeenv-server.log 2>&1 < /dev/null &"])
    for _ in range(80):
        try:
            httpx.get(f"{BASE}/tree", timeout=1).raise_for_status(); return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("controller did not come up")


def smaps(pid):
    out = subprocess.run(["sudo", "cat", f"/proc/{pid}/smaps_rollup"],
                         capture_output=True, text=True).stdout
    d = {}
    for ln in out.splitlines():
        for k in ("Rss", "Pss", "Shared_Clean", "Shared_Dirty",
                  "Private_Clean", "Private_Dirty", "Referenced"):
            if ln.startswith(k + ":"):
                d[k] = int(ln.split()[1]) / 1024.0   # -> MB
    d["Shared"] = d.get("Shared_Clean", 0) + d.get("Shared_Dirty", 0)
    d["Private"] = d.get("Private_Clean", 0) + d.get("Private_Dirty", 0)
    return d


def cpu_jiffies(pid):
    out = subprocess.run(["sudo", "cat", f"/proc/{pid}/stat"],
                         capture_output=True, text=True).stdout.split()
    # fields 14,15 = utime,stime (1-indexed); but comm may contain spaces -> split after ')'
    try:
        rest = out[out.index(")") if ")" in out else 1:]
    except ValueError:
        rest = out
    # robust: rfind the ')'
    raw = subprocess.run(["sudo", "cat", f"/proc/{pid}/stat"], capture_output=True, text=True).stdout
    after = raw[raw.rfind(")") + 1:].split()
    utime, stime = int(after[11]), int(after[12])   # 14th,15th overall
    return utime + stime          # clock ticks (100/s)


def ksm_write(key, val):
    subprocess.run(["sudo", "bash", "-c", f"echo {val} > {KSM}/{key}"], check=False)


def ksm_read(key):
    out = subprocess.run(["sudo", "cat", f"{KSM}/{key}"], capture_output=True, text=True).stdout.strip()
    try: return int(out)
    except ValueError: return out


def build_base(c, mb):
    e = c.post(f"{BASE}/env-instance", json={"bundle_path": BUNDLE}).json()
    eid, pid = e["env_id"], e["host_pid"]
    c.post(f"{BASE}/env-instance/{eid}/mcp", json={"jsonrpc":"2.0","id":1,"method":"tools/call",
        "params":{"name":"exec_python","arguments":{"code":
        f"W=bytearray({mb}*1024*1024)\nfor o in range(0,len(W),4096): W[o]=o&0xFF\nN=0",
        "auto_snapshot":False}}}, timeout=120)
    base_pid = pid
    snap = c.post(f"{BASE}/env-instance/{eid}/snapshot").json()["snapshot_id"]
    return eid, base_pid, snap


def mark_mergeable(c, eid):
    # CDLL(None) exposes libc symbols (prctl) without resolving libc.so.6 by path.
    # PR_SET_MEMORY_MERGE=67 (kernel>=6.4) marks ALL anon VMAs of this mm mergeable.
    code = ("import ctypes,os\n"
            "libc=ctypes.CDLL(None,use_errno=True)\n"
            "r=libc.prctl(67,1,0,0,0)\n"
            "err='' if r==0 else os.strerror(ctypes.get_errno())\n"
            "mg=sum(1 for ln in open('/proc/self/smaps') if ln.startswith('VmFlags') and ' mg' in ln)\n"
            "print('prctl_rc=%d %s mergeable_vmas=%d' % (r,err,mg))\n")
    r = c.post(f"{BASE}/env-instance/{eid}/mcp", json={"jsonrpc":"2.0","id":1,"method":"tools/call",
        "params":{"name":"exec_python","arguments":{"code":code,"auto_snapshot":False}}},
        timeout=60).json()
    res = r.get("result", {})
    return (res.get("stdout") or res.get("stderr") or str(r))[:200].strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mb", type=int, default=300, help="touched working set per rollout")
    ap.add_argument("--m", type=int, default=4, help="resident clones")
    args = ap.parse_args()
    reset_controller(warm_slots=args.m + 2)
    print(f"=== per-rollout MEMORY + CPU, and cross-rollout dedup "
          f"(working set {args.mb} MB, M={args.m} clones) ===\n")

    with httpx.Client(timeout=300) as c:
        # controller footprint
        srv_pid = int(subprocess.run(["pgrep","-f","python -m treeenv.main"],
                      capture_output=True,text=True).stdout.split()[0])
        sm = smaps(srv_pid)
        print(f"[controller] RSS={sm['Rss']:.0f}MB  PSS={sm['Pss']:.0f}MB  (the one stateful daemon)")

        eid0, base_pid, snap = build_base(c, args.mb)
        b = smaps(base_pid)
        print(f"[1 env, {args.mb}MB ws] RSS={b['Rss']:.0f}MB  PSS={b['Pss']:.0f}MB  "
              f"shared(file)={b['Shared']:.0f}MB  private(anon)={b['Private']:.0f}MB")
        c.delete(f"{BASE}/env-instance/{eid0}")

        # restore M clones from the one base
        envs = []
        for _ in range(args.m):
            r = c.post(f"{BASE}/v1/restore", json={"snapshot_id": snap}).json()
            envs.append((r["env_id"], r["host_pid"]))
        time.sleep(1.0)
        sms = [smaps(p) for _, p in envs]
        rss = sum(s["Rss"] for s in sms); pss = sum(s["Pss"] for s in sms)
        priv = sum(s["Private"] for s in sms); shar = sum(s["Shared"] for s in sms)
        print(f"\n[{args.m} clones, NO dedup]")
        print(f"   sum RSS={rss:.0f}MB   sum PSS={pss:.0f}MB   "
              f"(PSS<RSS by {rss-pss:.0f}MB = file-backed libs already shared)")
        print(f"   private(anon, the working set)={priv:.0f}MB  -> this is what KSM can dedup")

        # CPU duty cycle: idle envs over a 3s window
        t0 = [cpu_jiffies(p) for _, p in envs]
        time.sleep(3.0)
        t1 = [cpu_jiffies(p) for _, p in envs]
        busy = sum(b - a for a, b in zip(t0, t1)) / 100.0     # seconds of CPU
        print(f"\n[CPU] {args.m} idle envs over 3.0s wall: total CPU used = {busy:.3f}s "
              f"=> {100*busy/(3.0*args.m):.2f}% per env  (idle between turns => RAM, not CPU, binds)")

        # ---- KSM dedup demo ----
        print(f"\n[KSM dedup] marking envs mergeable (PR_SET_MEMORY_MERGE)...")
        for eid, _ in envs:
            print("   ", mark_mergeable(c, eid))
        ksm_write("pages_to_scan", 100000)
        ksm_write("sleep_millisecs", 20)
        ksm_write("run", 1)
        print(f"   ksmd running; scanning... (pages_sharing / sum PSS over time)")
        elapsed = 0
        for step in (5, 5, 8, 10):
            time.sleep(step); elapsed += step
            sharing = ksm_read("pages_sharing"); shared = ksm_read("pages_shared")
            pss_now = sum(smaps(p)["Pss"] for _, p in envs)
            saved = (sharing * 4096) / 1024 / 1024 if isinstance(sharing, int) else 0
            print(f"     t~{elapsed:2d}s  pages_sharing={sharing}  pages_shared={shared}  "
                  f"sum PSS={pss_now:.0f}MB  (RAM saved ~{saved:.0f}MB)")
        ksm_write("run", 0)
        pss_final = sum(smaps(p)["Pss"] for _, p in envs)
        print(f"\n   RESULT: sum PSS {pss:.0f}MB -> {pss_final:.0f}MB after dedup "
              f"({pss/max(pss_final,1):.1f}x less actual RAM for {args.m} clones).")
        print(f"   => M clones cost ~base + M.delta, not M.base. The memory ceiling on")
        print(f"      how many rollouts stay resident is the real lever, and it's movable.")
        for eid, _ in envs:
            c.delete(f"{BASE}/env-instance/{eid}")


if __name__ == "__main__":
    main()
