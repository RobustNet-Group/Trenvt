# TreeEnv — project-local Claude instructions

## Operating mode

**Make TreeEnv efficient and lightweight.** When you spot a potential
optimization that is local, low-risk, and clearly aligned with that goal,
just implement it and measure — do not pause to confirm. Save confirmation
for changes that are destructive, change a public API contract, or involve
trade-offs that the user has to weigh.

When in doubt: implement, measure, document, then summarize the result.
The user prefers to react to numbers over plans.

## What "efficient and lightweight" means here

- **Efficient**: low CRIU dump+restore latency, low per-turn overhead,
  small per-snapshot bytes-on-disk. Concretely, every per-turn or
  per-switch operation should be in the tens of milliseconds, not
  hundreds. Per-turn dumps should be small deltas, not full heaps.
- **Lightweight**: minimal moving parts in the controller. Prefer
  in-process socket I/O over shelled-out helpers; prefer one root-owned
  controller over per-op `sudo`; prefer extending the existing sentinel
  over adding a new daemon.

## Workflow conventions

- Record progress at each meaningful milestone in `doc/smoke_progress.md`
  (already established in feedback memory). One paragraph + measurements
  per milestone.
- The benchmark of record is `controller/tests/eval_aenv_multi.py`. The
  goal is for it to show TreeEnv winning vs cold-start on both time and
  disk across multiple AEnv-style tasks (shell + python).
- The controller normally runs as root via the recipe used by
  `eval_aenv_multi.py`'s `reset_controller()`. Don't change that.
