#!/usr/bin/env bash
# Reproduce clean run results for every recipe, serially (they share one
# controller on :8000; each eval relaunches it). Per-recipe logs + a combined
# transcript land in $OUT (default /tmp/treeenv_results). Used to regenerate
# doc/results.md.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
VENV="${TREEENV_VENV:-/home/ubuntu/.venv}"
if [ -f "$VENV/bin/activate" ]; then source "$VENV/bin/activate"; fi
OUT="${1:-/tmp/treeenv_results}"; mkdir -p "$OUT"

run() {  # name timeout file -- args...
  local name="$1" tmo="$2" file="$3"; shift 3
  echo "════════════════════ $name ════════════════════"
  timeout "$tmo" python "controller/tests/$file" "$@" > "$OUT/$name.log" 2>&1
  local rc=$?
  tail -n 40 "$OUT/$name.log"
  echo "[$name exit=$rc]"
}

run aenv_benchmark  300 eval_aenv_multi.py --k 8 --t 4
run searchr1        300 eval_searchr1.py --docs 60000 --k 6 --t 3
run swe             300 eval_swe.py --modules 4000 --k 6
run sql             300 eval_sql.py --users 50000 --orders 400000 --k 6 --t 2
run data_agent      300 eval_per_turn.py --orders 2000000 --users 200000 --g 3 --t 2
run compare_parallel 240 eval_parallel_vs_treeenv.py --r-mb 300 --n 8 --m 2 --t 2
run warmpool        240 eval_warmpool.py --g 6 --t 6

echo "════════════════════ ALL DONE -> $OUT ════════════════════"
