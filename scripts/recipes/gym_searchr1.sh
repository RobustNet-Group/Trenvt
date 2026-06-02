#!/usr/bin/env bash
# Recipe — Search-R1 gym (retrieval / QA).
#
# Gym shape: the policy interleaves reasoning with retrieval —
#   <search>query</search> -> env returns <information>top-k</information> ->
#   <answer>...</answer>, scored by exact-match against the gold answer.
# The expensive env init is the retrieval backend (load corpus + build BM25
# index). TreeEnv builds it ONCE in a base image and branches a rollout per
# sample (CRIU restore, no rebuild); the naive baseline rebuilds per episode.
#
# Expect: TreeEnv several-x faster end-to-end (doc/smoke_progress.md M23 ~3.62x).
# Offline (local corpus + BM25); no network.
#
# Args: --docs 80000  --k 8  --t 3   (corpus size / samples / turns)
# Prereqs: bash scripts/recipes/00_setup.sh
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
VENV="${TREEENV_VENV:-/home/ubuntu/.venv}"
if [ -f "$VENV/bin/activate" ]; then source "$VENV/bin/activate"; fi
exec python controller/tests/eval_searchr1.py "$@"
