#!/usr/bin/env bash
# Recipe — Terminal-Bench-2 agentic-training simulation (REAL agent traces).
#
# Drives real TB-2 trajectories through TreeEnv at RL-batch scale: 50 task prompts
# x 5 samples = 250 rollouts. Per step the generation wait = response_tokens x
# TPOT(200ms) (batch 256); the agent's literal shell command runs via /v1/pool_step
# with M warm slots; samples share their task's base snapshot (identical Docker
# bases dedup). Logs per-sample command / observation / FS-changes / switch-latency
# / exec-latency, plus a state oracle (journal integrity across every switch).
#
# REQUIRES NETWORK (unlike the offline gyms): the dataset is built from
#   - prompts + base images: the terminal-bench-2 repo (instruction.md + Dockerfile)
#   - real per-step traces:   harborframework/terminal-bench-2-leaderboard (HF)
# Cached at $TBENCH_DATA (default /tmp/tbench_dataset.json); delete it to rebuild.
# Override warm slots with M=8 (for the M-sweep) and output dir with OUT=/path.
#
# Expect (doc/smoke_progress.md M36): oracle PASS (0 violations), switch p50 ~265ms
#   fully hidden in the generation gap, exec invariant warm vs cold. Logs in $OUT.
#
# Prereqs: bash scripts/recipes/00_setup.sh
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
VENV="${TREEENV_VENV:-/home/ubuntu/.venv}"
if [ -f "$VENV/bin/activate" ]; then source "$VENV/bin/activate"; fi
DATA="${TBENCH_DATA:-/tmp/tbench_dataset.json}"
if [ ! -f "$DATA" ]; then
  echo "== building dataset (network: HF + GitHub) -> $DATA =="
  python controller/tests/prep_tbench_data.py --tasks 50 --samples 5 --max-steps 8 --out "$DATA"
fi
exec python controller/tests/eval_terminal_bench.py --source "$DATA" --prompts 50 --samples 5 \
     --m "${M:-32}" --tpot 0.2 --batch 256 --out "${OUT:-/tmp/tbench_sim}" "$@"
