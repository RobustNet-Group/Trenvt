"""RL-rollout access-pattern test for POST /v1/step.

Models the real use case: a model samples G=3 traces (A,B,C) for one task.
The traces generate IN PARALLEL on the (simulated) inference server, but
their tool calls land at different wall-clock times — so we interleave
them onto a SINGLE base image, time-multiplexing via /v1/step.

Schedule (A:4, B:3, C:2 turns) — deliberately interleaved so almost every
step is a switch to a different branch:

    A B C A B C A B A          (9 tool calls total)

Each trace keeps a private counter `n` and a private `sid` in its Python
interpreter. If the branches were not isolated (e.g. shared process or a
leaked switch), the counters/sids would be wrong. At the end we restore
each trace's final leaf and assert n == that trace's turn count and the
sid never got cross-contaminated.

Must run as root (CRIU). Assumes the controller is up at 127.0.0.1:8000.
"""

from __future__ import annotations

import statistics
import sys
import time

import httpx

BASE = "http://127.0.0.1:8000"
BUNDLE = "/var/lib/treeenv/bundles/test"


def ok(label, val=None):
    print(f"  OK  {label}" + (f": {val!r}" if val is not None else ""))


def step_code(sid: str) -> str:
    # First activation sets sid; every activation bumps n. Reads any
    # pre-existing sid so a leaked/shared process would surface as a
    # wrong sid at verify time.
    return (
        "import sys\n"
        f"globals().setdefault('sid', {sid!r})\n"
        "globals()['n'] = globals().get('n', 0) + 1\n"
        "sys.stdout.write(f\"{globals()['sid']}:{globals()['n']}\")\n"
    )


def verify_code() -> str:
    return ("import sys\n"
            "sys.stdout.write(f\"{globals().get('sid')}:{globals().get('n')}\")\n")


def main() -> int:
    print("=== /v1/step RL-rollout pattern (A:4 B:3 C:2, interleaved) ===")
    c = httpx.Client(timeout=120)

    # --- shared base image for the whole group ---
    print("\n-- build the shared base image --")
    base = c.post(f"{BASE}/env-instance", json={"bundle_path": BUNDLE}).json()
    base_env = base["env_id"]
    # a touch of common setup, so the base carries real state
    c.post(f"{BASE}/env-instance/{base_env}/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "exec_python",
                   "arguments": {"code": "TASK='debug-xyz'", "auto_snapshot": False}}})
    base_snap = c.post(f"{BASE}/env-instance/{base_env}/snapshot").json()["snapshot_id"]
    c.delete(f"{BASE}/env-instance/{base_env}")
    ok("base snapshot", base_snap)

    # --- group bookkeeping (this is what an RL trainer would hold) ---
    leaves = {"A": base_snap, "B": base_snap, "C": base_snap}
    turns = {"A": 0, "B": 0, "C": 0}
    schedule = ["A", "B", "C", "A", "B", "C", "A", "B", "A"]

    cur_env: str | None = None
    prev_sid: str | None = None
    step_ms: list[float] = []
    switch_ms: list[float] = []

    print("\n-- interleaved rollout via /v1/step --")
    sw_no = 0
    for sid in schedule:
        t0 = time.monotonic()
        resp = c.post(f"{BASE}/v1/step", json={
            "to_snapshot": leaves[sid],
            "from_env_id": cur_env,
            "tool": {"name": "exec_python",
                     "arguments": {"code": step_code(sid)}},
            "auto_snapshot": False,           # leader mode — dump deferred
        }).json()
        rt = (time.monotonic() - t0) * 1000
        step_ms.append(rt)

        if "result" not in resp:
            raise AssertionError(f"step failed for {sid}: {resp}")
        out = resp["result"]["stdout"]
        turns[sid] += 1
        # the freed (previous) trace's new resume point
        if resp.get("freed_leaf_snapshot_id") and prev_sid is not None:
            leaves[prev_sid] = resp["freed_leaf_snapshot_id"]

        if resp.get("switch_ms") is not None:
            sw_no += 1
            switch_ms.append(resp["switch_ms"])
            print(f"  [switch #{sw_no} {prev_sid}->{sid}]  dump={resp['dump_ms']:.1f} "
                  f"restore={resp['restore_ms']:.1f} wall={resp['switch_ms']:.1f}  "
                  f"exec={resp['exec_ms']:.1f}  rt={rt:.1f} ms")
        else:
            print(f"  [cold-branch {sid}]  restore={resp.get('restore_ms')}  "
                  f"exec={resp['exec_ms']:.1f}  rt={rt:.1f} ms")

        cur_env = resp["env_id"]
        prev_sid = sid
        # the live trace should report its own sid and a counter == turns so far
        assert out == f"{sid}:{turns[sid]}", \
            f"trace {sid} state wrong: got {out!r}, want {sid}:{turns[sid]}"

    # the last live trace hasn't been dumped (leader mode) — snapshot it now
    final = c.post(f"{BASE}/env-instance/{cur_env}/snapshot").json()
    leaves[prev_sid] = final["snapshot_id"]
    c.delete(f"{BASE}/env-instance/{cur_env}")

    ok("turn counts", turns)
    assert turns == {"A": 4, "B": 3, "C": 2}, turns

    # --- verify each trace's FINAL leaf restores to the right isolated state ---
    print("\n-- verify each trace's final leaf (state isolation) --")
    for sid in ("A", "B", "C"):
        env = c.post(f"{BASE}/v1/restore",
                     json={"snapshot_id": leaves[sid]}).json()
        eid = env["env_id"]
        r = c.post(f"{BASE}/env-instance/{eid}/mcp", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "exec_python",
                       "arguments": {"code": verify_code(), "auto_snapshot": False}}}).json()
        got = r["result"]["stdout"]
        want = f"{sid}:{turns[sid]}"
        if got != want:
            raise AssertionError(f"trace {sid} final state wrong: got {got!r}, want {want!r}")
        ok(f"trace {sid} restored leaf", got)
        c.delete(f"{BASE}/env-instance/{eid}")

    print("\n-- latency --")
    print(f"  /v1/step round-trip   n={len(step_ms)} "
          f"min={min(step_ms):.0f} p50={sorted(step_ms)[len(step_ms)//2]:.0f} "
          f"max={max(step_ms):.0f} mean={statistics.mean(step_ms):.0f} ms")
    if switch_ms:
        print(f"  switch (dump‖restore) n={len(switch_ms)} "
              f"min={min(switch_ms):.0f} p50={sorted(switch_ms)[len(switch_ms)//2]:.0f} "
              f"max={max(switch_ms):.0f} mean={statistics.mean(switch_ms):.0f} ms")

    # Averaged per-switch sub-phase breakdown — the material for deciding
    # where to spend optimization effort. The controller logs the full
    # breakdown for EVERY switch (Controller.switch_env), so we read it back
    # from the server log rather than carrying it on the hot-path response.
    _print_phase_breakdown(len(switch_ms))

    print("\n=== PASS ===")
    return 0


PHASE_ORDER = ["lock_acquire_ms", "prep_ms", "parallel_dump_restore_ms",
               "clear_softdirty_ms", "sqlite_batched_ms", "kill_old_ms",
               "total_inside_lock_ms"]


def _print_phase_breakdown(n_switches: int, log_path: str = "/tmp/treeenv-server.log") -> None:
    """Parse the last n_switches 'phases={...}' lines the controller logged
    and print the averaged sub-step breakdown."""
    import ast
    import re
    try:
        with open(log_path) as f:
            lines = [ln for ln in f if "phases={" in ln]
    except OSError as e:
        print(f"  (could not read {log_path}: {e})")
        return
    lines = lines[-n_switches:]
    acc: dict[str, list[float]] = {}
    for ln in lines:
        m = re.search(r"phases=(\{.*\})", ln)
        if not m:
            continue
        try:
            d = ast.literal_eval(m.group(1))
        except (ValueError, SyntaxError):
            continue
        for k, v in d.items():
            acc.setdefault(k, []).append(float(v))
    if not acc:
        print("  (no switch phase lines found in log)")
        return
    print(f"\n-- switch sub-phase breakdown (mean over {len(lines)} switches, "
          f"from controller log) --")
    for k in PHASE_ORDER:
        if k in acc:
            xs = acc[k]
            print(f"    {k:28s} mean={statistics.mean(xs):6.2f}  max={max(xs):6.2f} ms")


if __name__ == "__main__":
    sys.exit(main())
