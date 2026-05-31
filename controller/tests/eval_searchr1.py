"""Search-R1-style agent env on TreeEnv vs a naive (rebuild-per-episode)
baseline.

Search-R1 (Jin et al.) trains an LLM to interleave reasoning with calls to
a retriever: the policy emits  <search>query</search>, the env returns
<information>top-k passages</information>, and finally <answer>...</answer>
is scored (exact-match) against the gold answer. The EXPENSIVE part of the
env is the retrieval backend — loading a corpus and building an index.

That heavy one-time init is exactly what TreeEnv amortizes: build the index
ONCE in a base image, snapshot it, then branch a rollout per sample
(CRIU restore, no rebuild). The naive baseline pays the index build for
every episode.

This benchmark builds a local corpus + a hand-rolled BM25 index (pure
stdlib, fully offline — no network/pip), runs a scripted search→answer
rollout (we measure the ENV machinery + TreeEnv amortization, not LLM
skill, so the policy is deterministic and retrieval-driven), and compares:

  naive   : per sample -> create env, BUILD INDEX, run T turns, destroy
  treeenv : BUILD INDEX once -> snapshot -> per sample branch + run T turns

Reward = exact-match on the final answer (should be ~1.0 when retrieval
works), so we also verify correctness in both modes.
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import time

import httpx

BASE = "http://127.0.0.1:8000"
BUNDLE_DEFAULT = "/var/lib/treeenv/bundles/test"


# ============== the env, as code run inside the sentinel ================
# Heavy init: generate a synthetic-but-realistic corpus of factual docs and
# build a BM25 index over it (term postings, doc lengths, idf). With N~80k
# docs this is seconds of CPU + hundreds of MB resident — the cost TreeEnv
# amortizes. Verifiable QA: each fact doc yields a question with a known
# gold answer.

SETUP_CODE = r"""
import math, random, re, time
_t0 = time.monotonic()
random.seed(1234)

# A closed vocabulary of entities so questions have unambiguous gold answers.
_SUBJECTS = [f"Entity{i:05d}" for i in range(N_DOCS)]
_CITIES   = [f"City{(i*7919) % N_DOCS:05d}" for i in range(N_DOCS)]
_FILLER = ("the regional administrative seat and principal economic hub of "
           "the surrounding province according to the latest survey").split()

DOCS = []        # id -> text
GOLD = {}        # subject -> answer (the city)
for i in range(N_DOCS):
    subj, city = _SUBJECTS[i], _CITIES[i]
    GOLD[subj] = city
    # a document that states the fact, padded with filler so retrieval is non-trivial
    pad = " ".join(random.choice(_FILLER) for _ in range(20))
    DOCS.append(f"{subj} is a country . its capital city is {city} . {pad}")

# Build BM25 index (Okapi BM25).
def _tok(s): return re.findall(r"[a-z0-9]+", s.lower())
DF = {}                       # term -> doc frequency
POSTINGS = {}                 # term -> list[(doc_id, tf)]
DOC_LEN = [0]*N_DOCS
for did, text in enumerate(DOCS):
    tf = {}
    for w in _tok(text):
        tf[w] = tf.get(w, 0) + 1
    DOC_LEN[did] = sum(tf.values())
    for w, f in tf.items():
        DF[w] = DF.get(w, 0) + 1
        POSTINGS.setdefault(w, []).append((did, f))
AVGDL = sum(DOC_LEN) / N_DOCS
IDF = {w: math.log(1 + (N_DOCS - df + 0.5) / (df + 0.5)) for w, df in DF.items()}
_K1, _B = 1.5, 0.75

import string as _string
def normalize_answer(s):
    # Search-R1 qa_em.normalize_answer: drop articles, lowercase, strip
    # punctuation, collapse whitespace.
    s = s.lower()
    s = "".join(ch if ch not in _string.punctuation else " " for ch in s)
    s = re.sub(r"\b(a|an|the)\b", " ", s)
    return " ".join(s.split())

def search(query, k=3):
    scores = {}
    for w in set(_tok(query)):
        if w not in POSTINGS:
            continue
        idf = IDF[w]
        for did, f in POSTINGS[w]:
            dl = DOC_LEN[did]
            s = idf * (f * (_K1 + 1)) / (f + _K1 * (1 - _B + _B * dl / AVGDL))
            scores[did] = scores.get(did, 0.0) + s
    top = sorted(scores, key=scores.get, reverse=True)[:k]
    return [DOCS[d] for d in top]

def retrieve_block(query, k=3):
    # the env's observation: Search-R1 wraps passages in <information>.
    ps = search(query, k)
    body = "\n".join("%d. %s" % (i + 1, p) for i, p in enumerate(ps))
    return "<information>\n%s\n</information>" % body

INIT_MS = (time.monotonic() - _t0) * 1000.0
import sys; sys.stdout.write("INIT_MS=%.0f docs=%d terms=%d" % (INIT_MS, len(DOCS), len(POSTINGS)))
"""

# One faithful Search-R1 rollout for a question: the policy emits
# <search>..</search>, the env returns <information>..</information>, the
# policy emits <answer>..</answer>, scored by exact-match on normalize_answer.
# The "policy" here is deterministic (retrieval-driven) — we are measuring
# the env machinery + TreeEnv amortization, not LLM skill.
TURN_CODE = r"""
import re, sys
_subj = SUBJECTS_TO_ASK[TURN_I]
# --- policy turn 1: search ---
_action1 = "<think>need the capital</think><search>capital city of %s</search>" % _subj
_q = re.search(r"<search>(.*?)</search>", _action1).group(1)
_obs = retrieve_block(_q, k=3)                      # env observation
# --- policy turn 2: read <information>, answer ---
_pred = "unknown"
m = re.search(r"capital city is (\S+)", _obs)
if m: _pred = m.group(1)
_action2 = "<answer>%s</answer>" % _pred
# --- env reward: EM on normalize_answer of last <answer> vs gold ---
_ans = re.search(r"<answer>(.*?)</answer>", _action2).group(1)
_em = int(normalize_answer(_ans) == normalize_answer(GOLD[_subj]))
LAST_ANSWER, LAST_GOLD, LAST_EM = _ans, GOLD[_subj], _em
sys.stdout.write("turn=%d subj=%s ans=%s gold=%s em=%d" % (TURN_I, _subj, _ans, GOLD[_subj], _em))
"""

VERIFY_CODE = r"""
import sys
# the env retained its index + the per-sample question schedule across restore
ok = LAST_EM and ('search' in dir()) and (len(DOCS) == N_DOCS)
sys.stdout.write("verify sid=%s last_em=%d docs=%d ok=%d" %
                 (SAMPLE_ID, LAST_EM, len(DOCS), int(bool(ok))))
"""


# ============== controller helpers ======================================

def mcp(c, env, code, auto):
    r = c.post(f"{BASE}/env-instance/{env}/mcp", json={"jsonrpc": "2.0", "id": 1,
        "method": "tools/call", "params": {"name": "exec_python",
        "arguments": {"code": code, "timeout": 180, "auto_snapshot": auto}}}).json()
    return r["result"]


def create(c, bundle=None, from_snap=None):
    body = {"from_snapshot": from_snap} if from_snap else {"bundle_path": bundle}
    return c.post(f"{BASE}/env-instance", json=body).json()


def snapshot(c, env):
    return c.post(f"{BASE}/env-instance/{env}/snapshot").json()["snapshot_id"]


def destroy(c, env):
    c.delete(f"{BASE}/env-instance/{env}")


def reset_controller():
    subprocess.run(["sudo", "pkill", "-9", "-f", "python -m treeenv.main"], check=False)
    subprocess.run(["sudo", "rm", "-rf", "/var/lib/treeenv/nodes",
                    "/var/lib/treeenv/treeenv.db", "/var/lib/treeenv/treeenv.db-wal",
                    "/var/lib/treeenv/treeenv.db-shm", "/tmp/treeenv-server.log"], check=False)
    subprocess.run(["sudo", "mkdir", "-p", "/var/lib/treeenv/nodes"], check=True)
    time.sleep(0.5)
    subprocess.Popen(["sudo", "bash", "-c",
        "source /home/ubuntu/.venv/bin/activate && cd /workspace/controller && "
        "nohup python -m treeenv.main > /tmp/treeenv-server.log 2>&1 < /dev/null &"])
    for _ in range(60):
        try:
            httpx.get(f"{BASE}/tree", timeout=1).raise_for_status(); return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("controller did not come up")


# per-sample question schedule (which entities this sample will ask about)
def schedule_code(sample_id, k, t):
    # deterministic distinct subjects per sample (by index, mod N_DOCS).
    seed = (int(sample_id[1:]) if sample_id[1:].isdigit() else 0) * t
    return (f"SAMPLE_ID={sample_id!r}\n"
            f"SUBJECTS_TO_ASK=['Entity%05d' % (({seed}+j) % N_DOCS) for j in range({t})]\n"
            "TURN_I=0\nLAST_ANSWER=None\nLAST_GOLD=None\nLAST_EM=0")


def run_naive(c, n_docs, k, t):
    wall0 = time.monotonic()
    setup_ms, ems, verified = [], [], 0
    for s in range(k):
        sid = f"S{s}"
        env = create(c, bundle=BUNDLE_DEFAULT)["env_id"]
        # heavy init EVERY episode
        r = mcp(c, env, f"N_DOCS={n_docs}\n" + SETUP_CODE, auto=False)
        setup_ms.append(float(r["stdout"].split("INIT_MS=")[1].split()[0]))
        mcp(c, env, schedule_code(sid, k, t), auto=False)
        for ti in range(t):
            out = mcp(c, env, f"TURN_I={ti}\n" + TURN_CODE, auto=False)["stdout"]
            ems.append(int(out.split("em=")[1]))
        v = mcp(c, env, VERIFY_CODE, auto=False)["stdout"]
        verified += int("ok=1" in v)
        destroy(c, env)
    return {"wall_s": time.monotonic() - wall0, "setup_ms": setup_ms,
            "em": ems, "verified": verified}


def run_treeenv(c, n_docs, k, t):
    wall0 = time.monotonic()
    # heavy init ONCE
    base_env = create(c, bundle=BUNDLE_DEFAULT)["env_id"]
    r = mcp(c, base_env, f"N_DOCS={n_docs}\n" + SETUP_CODE, auto=False)
    base_init_ms = float(r["stdout"].split("INIT_MS=")[1].split()[0])
    base_snap = snapshot(c, base_env)
    destroy(c, base_env)

    branch_ms, ems, verified = [], [], 0
    for s in range(k):
        sid = f"S{s}"
        t_b = time.monotonic()
        env = create(c, from_snap=base_snap)["env_id"]   # CRIU restore, NO rebuild
        branch_ms.append((time.monotonic() - t_b) * 1000)
        mcp(c, env, schedule_code(sid, k, t), auto=False)
        for ti in range(t):
            out = mcp(c, env, f"TURN_I={ti}\n" + TURN_CODE, auto=False)["stdout"]
            ems.append(int(out.split("em=")[1]))
        v = mcp(c, env, VERIFY_CODE, auto=False)["stdout"]
        verified += int("ok=1" in v)
        destroy(c, env)
    return {"wall_s": time.monotonic() - wall0, "base_init_ms": base_init_ms,
            "branch_ms": branch_ms, "em": ems, "verified": verified}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--docs", type=int, default=80000)
    ap.add_argument("--k", type=int, default=8)
    ap.add_argument("--t", type=int, default=3)
    args = ap.parse_args()
    print(f"=== Search-R1-style env: TreeEnv vs naive  (docs={args.docs} K={args.k} T={args.t}) ===")

    with httpx.Client(timeout=600) as c:
        print("\n-- naive (rebuild index per episode) --")
        reset_controller()
        nai = run_naive(c, args.docs, args.k, args.t)
        print(f"  wall={nai['wall_s']:.2f}s  index build/episode mean={statistics.mean(nai['setup_ms']):.0f} ms"
              f"  EM={statistics.mean(nai['em']):.2f}  verified={nai['verified']}/{args.k}")

        print("\n-- treeenv (build index once, branch per sample) --")
        reset_controller()
        te = run_treeenv(c, args.docs, args.k, args.t)
        print(f"  wall={te['wall_s']:.2f}s  index build ONCE={te['base_init_ms']:.0f} ms"
              f"  branch(restore) mean={statistics.mean(te['branch_ms']):.0f} ms"
              f"  EM={statistics.mean(te['em']):.2f}  verified={te['verified']}/{args.k}")

        speedup = nai["wall_s"] / te["wall_s"] if te["wall_s"] else float("inf")
        print("\n" + "=" * 60)
        print(f"  wall: naive {nai['wall_s']:.2f}s  vs  treeenv {te['wall_s']:.2f}s  "
              f"=> {speedup:.2f}x")
        print(f"  index build paid: naive {args.k}x ({statistics.mean(nai['setup_ms'])*args.k/1000:.1f}s total) "
              f"vs treeenv 1x ({te['base_init_ms']/1000:.1f}s)")
        ok = (nai["verified"] == args.k and te["verified"] == args.k)
        print(f"  correctness: naive {nai['verified']}/{args.k}, treeenv {te['verified']}/{args.k} "
              f"-> {'PASS' if ok else 'FAIL'}")
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
