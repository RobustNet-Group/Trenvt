"""Where does the 296ms restore come from, and can --lazy-pages cut it?

Build a ~300MB base, then restore it two ways and time each:
  EAGER: criu restore populates every page before returning (current path).
  LAZY:  criu lazy-pages daemon + criu restore --lazy-pages returns as soon
         as the process is RESUMED (anon VMAs registered via userfaultfd);
         pages fault in on demand. Measure time-to-resume and time-to-first-
         response (the process is live and usable much sooner).
"""
import os, subprocess, time
import httpx

BASE = "http://127.0.0.1:8000"; BUNDLE = "/var/lib/treeenv/bundles/test"
ROOTFS = f"{BUNDLE}/rootfs"; NODES = "/var/lib/treeenv/nodes"
COMMON = ["--shell-job","--file-locks","--tcp-established","--ext-unix-sk",
          "--link-remap","--skip-in-flight","--evasive-devices","--manage-cgroups=ignore"]
c = httpx.Client(timeout=300)


def mcp(env, code, auto=False):
    return c.post(f"{BASE}/env-instance/{env}/mcp", json={"jsonrpc":"2.0","id":1,
        "method":"tools/call","params":{"name":"exec_python",
        "arguments":{"code":code,"timeout":120,"auto_snapshot":auto}}}).json()


# build a ~300MB base
be = c.post(f"{BASE}/env-instance", json={"bundle_path": BUNDLE}).json()["env_id"]
mcp(be, "W=bytearray(300*1024*1024)\n"
        "for o in range(0,len(W),4096): W[o]=o&0xFF\n"
        "import hashlib; D={i:hashlib.sha1(str(i).encode()).hexdigest() for i in range(400_000)}")
snap = c.post(f"{BASE}/env-instance/{be}/snapshot").json()["snapshot_id"]
img = f"{NODES}/{snap}/criu"
size_mb = os.path.getsize(f"{img}/pages-1.img")/1024/1024
c.delete(f"{BASE}/env-instance/{be}")
print(f"base image pages = {size_mb:.0f} MB ({snap})\n")


def eager():
    wd = f"/tmp/lz_eager_wd"; pf = "/tmp/lz_eager.pid"
    subprocess.run(["rm","-rf",wd]); os.makedirs(wd)
    t0 = time.monotonic()
    r = subprocess.run(["criu","restore","--images-dir",img,"--work-dir",wd,
        "--restore-detached","--restore-sibling",*COMMON,"--pidfile",pf,"--root",ROOTFS],
        capture_output=True, text=True)
    dt = (time.monotonic()-t0)*1000
    pid = int(open(pf).read()) if os.path.exists(pf) else None
    return dt, pid, r.returncode


def lazy():
    wd = f"/tmp/lz_lazy_wd"; pf = "/tmp/lz_lazy.pid"
    subprocess.run(["rm","-rf",wd]); os.makedirs(wd)
    sock = f"{wd}/lazy-pages.socket"
    daemon = subprocess.Popen(["criu","lazy-pages","--images-dir",img,"--work-dir",wd],
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    for _ in range(200):
        if os.path.exists(sock): break
        time.sleep(0.005)
    t0 = time.monotonic()
    r = subprocess.run(["criu","restore","--images-dir",img,"--work-dir",wd,
        "--restore-detached","--restore-sibling","--lazy-pages",*COMMON,"--pidfile",pf,"--root",ROOTFS],
        capture_output=True, text=True)
    resume_ms = (time.monotonic()-t0)*1000
    pid = int(open(pf).read()) if os.path.exists(pf) else None
    # time to first response: write to the restored sentinel's repl.sock
    import socket, json
    t1 = time.monotonic(); resp_ms = -1
    if pid:
        sp = f"/proc/{pid}/root/tmp/repl.sock"
        for _ in range(400):
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(5)
                s.connect(sp)
                payload = json.dumps({"op":"exec_python","code":"x=1"}).encode()
                s.sendall(len(payload).to_bytes(4,"little")+payload)
                hdr=s.recv(4); n=int.from_bytes(hdr,"little"); s.recv(n); s.close()
                resp_ms = (time.monotonic()-t1)*1000; break
            except OSError:
                time.sleep(0.005)
    return resume_ms, resp_ms, pid, r.returncode, daemon


print("EAGER (current path):")
for i in range(2):
    dt, pid, rc = eager()
    print(f"  restore-to-fully-populated: {dt:.0f} ms (rc={rc})")
    if pid: subprocess.run(["kill","-9",str(pid)])
    time.sleep(0.3)

print("\nLAZY (--lazy-pages):")
for i in range(2):
    resume_ms, resp_ms, pid, rc, daemon = lazy()
    print(f"  restore-to-RESUME: {resume_ms:.0f} ms   first-response (usable): {resp_ms:.0f} ms (rc={rc})")
    if pid: subprocess.run(["kill","-9",str(pid)])
    try: daemon.terminate(); daemon.wait(timeout=5)
    except Exception: pass
    time.sleep(0.3)
print("\nDONE")
