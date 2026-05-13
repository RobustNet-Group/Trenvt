# `.legacy/` — superseded files

These files document earlier iterations of TreeEnv and are kept in-tree
only for archaeology. They are *not* on any code path the live system
uses today, and they may not even compile against the current API.

## What's here

- `controller_tests/demo_python_tree.py`,
  `controller_tests/demo_tree.py` — early single-process demos used to
  validate the CRIU branching workflow before the controller existed.
- `controller_tests/eval_full.py`,
  `controller_tests/eval_branching.py` — pre-multi-task evals.
  Superseded by `controller/tests/eval_aenv_multi.py`, which is the
  benchmark of record.
- `controller_tests/run_smoke.sh` — early end-to-end shell smoke.
- `scripts/smoke_chain_and_tree.sh` — the very first
  CRIU+runc dump/restore/branch validator. Most of the flags in
  `mechanism.py` came directly from this script; it's preserved as the
  reference for "what set of flags actually works."
- `controller_treeenv/_repl_client.py` — non-root sentinel helper.
  The controller now always runs as root (see `scripts/run_controller.sh`)
  and connects to `/proc/<pid>/root/tmp/repl.sock` directly, so this
  fallback path is gone.

If you need to revive one of these, start by re-checking it against
the current `controller/treeenv/*` API; most of them call into older
shapes.
