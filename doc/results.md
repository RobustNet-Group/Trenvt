# Reproduced recipe results

Clean run of every recipe via `bash scripts/recipes/run_all.sh` (2026-06-02).
Each row is the exact command + its headline numbers; full per-recipe logs are
written to `/tmp/treeenv_results/<name>.log`. All correctness checks PASS.

> Configs are sized for a quick, bounded reproduction; the speedups grow with
> heavier setup (more docs / modules / rows), since TreeEnv amortizes a larger
> one-time init. See `doc/smoke_progress.md` for the heavy-config numbers.

## Benchmark of record — AEnv multi  (`benchmark_aenv.sh`, K=8 × T=4)

| task | cold start | treeenv | speedup | disk cold | disk te | disk ratio | verifs |
|------|-----------:|--------:|--------:|----------:|--------:|-----------:|:------:|
| shell  | (setup saved 10.7 s) | | **3.89×** | | | **4.02×** | 8/8 PASS |
| python | 16.66 s | 5.82 s | **2.86×** | 265 M | 57 M | **4.69×** | 8/8 PASS |

Per-op (treeenv): branch restore ≈ 170–210 ms, switch restore ≈ **100–136 ms**,
per-turn tool call ≈ **3 ms**, env delete ≈ 4–5 ms. Verdict: **PASS**.

## Search-R1 gym — retrieval/QA  (`gym_searchr1.sh --docs 60000 --k 6 --t 3`)

naive (rebuild index per episode) **14.91 s** → treeenv (build once, branch) **5.20 s** = **2.87×**.
Index build paid 6× (11.7 s) vs 1× (1.9 s); branch restore mean 231 ms. EM 1.00, verified **6/6**. **PASS**.

## SWE / coding gym — edit + test  (`gym_swe.sh --modules 4000 --k 6`)

naive **8.51 s** → treeenv **2.77 s** = **3.08×**. Repo build paid 6× vs 1×; branch mean 181 ms.
**FS isolation**: edited file changes in branch A; sibling branch B (unedited) is unaffected → edits isolated. Correctness **6/6**. **PASS**.

## text2sql gym  (`gym_sql.sh --users 50000 --orders 400000 --k 6 --t 2`)

naive **7.95 s** → treeenv **2.91 s** = **2.73×**. DB build paid 6× vs 1×; branch restore mean 179 ms.
The in-memory SQLite (a C-extension's heap) **survived CRIU restore** — result-set match, verified **6/6**. **PASS**.

## GB-class data agent — per-turn breakdown  (`gym_data_agent.sh --orders 2000000 --g 3 --t 2`)

The point isn't wall-clock, it's per-tool-call latency:

| | warm (resident) | cold (restore) |
|---|--:|--:|
| **tool-call `exec` (the query)** | **≈ 144 ms** | **≈ 144 ms** — identical |
| activate (switch) | ~0 ms | ≈ 325 ms (paid *between* turns) |

`exec` is identical warm vs cold ⇒ **TreeEnv never touches the tool path**. With a
realistic multi-second generation gap, the 325 ms restore is ~25× smaller than the
gap and overlaps generation, so perceived tool-call latency stays ≈ `exec`.

## TreeEnv vs N parallel containers  (`compare_parallel.sh --r-mb 300 --n 8 --m 2`)

| | live | peak RSS |
|---|--:|--:|
| N parallel (all resident) | 8 | **2.41 GB** (8×R) |
| TreeEnv (warm pool ≤ M) | ≤ 2 | **0.61 GB** (2×R) |

**4.0× less peak RAM.** For light R, N-parallel fits and is free; for heavy R it
hits the RAM wall and TreeEnv is the only way to serve N ≫ M.

## Warm-pool throughput  (`warmpool_throughput.sh --g 6 --t 6`, 36 calls)

| schedule | M=1 | M=3 | M=6 (=G) |
|---|--:|--:|--:|
| round_robin (hit% / calls·s⁻¹) | 0.0% / 3.5 | 0.0% / 3.3 | 83.3% / 21.2 |
| hot_set (hit% / calls·s⁻¹) | 30.6% / 4.5 | 77.8% / 17.1 | 83.3% / 29.3 |

All resident (M=G) gives **6.1×** throughput on round-robin (eliminates restores);
with locality (hot_set) even **M=3 < G** gets **3.8×**. Round-robin with M<G thrashes
(LRU-pessimal) — consistent with the access-pattern study in `doc/findings.md`.
