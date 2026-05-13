"""Smoke test for the SkyRL adapter.

Drives the adapter through one episode and one branch, verifying:
- init() creates an env-instance on the controller.
- step() dispatches via MCP and returns SkyRL-shaped output.
- The persistent shell subprocess remembers state across steps.
- branch() forks a sibling env that shares the same prior conversation
  and the same captured state.
- close() cleans up the env-instance.

Assumes the controller is running at http://127.0.0.1:8000.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# Make `import treeenv.skyrl_adapter` work without installing the pkg.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from treeenv.skyrl_adapter import TreeEnvBaseTextEnv  # noqa: E402


def assert_eq(label, got, want):
    if got != want:
        raise AssertionError(f"{label}: expected {want!r}, got {got!r}")
    print(f"  OK  {label}: {got!r}")


def main() -> int:
    print("=== SkyRL adapter smoke ===")
    env = TreeEnvBaseTextEnv(
        bundle_path="/var/lib/treeenv/bundles/test",
        tool="execute_command",
        system_prompt="You are a shell agent.",
        max_turns=4,
    )

    obs, info = env.init([{"role": "user", "content": "go"}])
    print(f"\n-- after init --")
    print(f"  env_id          : {info['env_id']}")
    print(f"  conversation    : {len(obs)} messages")
    assert_eq("system prompt present", obs[0]["role"], "system")

    # Turn 1: agent says "export FOO=hello" via JSON tool-call.
    action1 = json.dumps({"tool": "execute_command",
                          "args": {"command": "export FOO=hello && echo set"}})
    out1 = env.step(action1)
    print(f"\n-- after step 1 (set FOO=hello via JSON tool call) --")
    print(f"  obs            : {out1['observations'][-1]['content'][:200]}")
    print(f"  snapshot_id    : {out1['metadata']['snapshot_id']}")
    print(f"  done           : {out1['done']}")
    assert_eq("not done after 1 turn", out1["done"], False)

    # Turn 2: bare string action — default parser treats as command.
    out2 = env.step("echo FOO is $FOO")
    print(f"\n-- after step 2 (bare-string action) --")
    out_text = out2["observations"][-1]["content"]
    print(f"  obs            : {out_text[:200]}")
    assert "FOO is hello" in out_text, f"persistent shell state lost: {out_text!r}"
    print(f"  OK  bash subprocess retained FOO across steps")

    # Branch off the current snapshot. The sibling sees the same FOO.
    print(f"\n-- branching --")
    sibling = env.branch()
    print(f"  sibling.env_id : {sibling._env_id}")
    out_s = sibling.step("echo branch sees $FOO")
    sib_text = out_s["observations"][-1]["content"]
    assert "branch sees hello" in sib_text, (
        f"sibling lost shell state across branch: {sib_text!r}"
    )
    print(f"  OK  sibling sees the same FOO ({sib_text!r})")

    # Mutate the original — sibling should NOT be affected.
    env.step("export FOO=mutated && echo done")
    out_check = sibling.step("echo sibling still sees $FOO")
    sib_text2 = out_check["observations"][-1]["content"]
    assert "sibling still sees hello" in sib_text2, (
        f"sibling state contaminated by parent mutation: {sib_text2!r}"
    )
    print(f"  OK  sibling's shell state is independent ({sib_text2!r})")

    sibling.close()
    env.close()
    print(f"\n=== PASS ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
