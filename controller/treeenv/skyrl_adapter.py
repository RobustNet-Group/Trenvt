"""SkyRL `BaseTextEnv`-compatible adapter for TreeEnv.

Lets a SkyRL-Gym trainer use TreeEnv as the underlying environment:
no HTTP plumbing in the trainer's code. Each step's tool call is
routed through the controller's MCP endpoint; per-turn snapshots are
auto-created by the controller; the env-instance lives for the full
trajectory and is destroyed on `close()`.

We intentionally do NOT import `skyrl_gym` here — that would make
`treeenv` depend on it. Instead we duck-type `BaseTextEnv` so this
class can be used standalone (or composed with `skyrl_gym.Env` via
multiple inheritance in user code).

Usage from a SkyRL training loop:

    from treeenv.skyrl_adapter import TreeEnvBaseTextEnv

    env = TreeEnvBaseTextEnv(
        controller_url="http://127.0.0.1:8000",
        bundle_path="/var/lib/treeenv/bundles/test",
        tool="execute_command",         # which MCP tool to dispatch
        system_prompt="You are an agent that runs shell commands.",
        max_turns=10,
    )
    obs, info = env.init([])             # ConversationType
    while not done:
        action = model.generate(obs)     # str — the LLM's tool call
        out = env.step(action)
        obs = out["observations"]
        done = out["done"]
    env.close()

Branching (TreeEnv-native, not in SkyRL's interface): the trainer can
call `env.branch()` at any point to fork an additional env-instance
from the current state. Useful for tree-search rollouts.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx


# ============== plain-data interface contract ===========================
# We duck-type SkyRL's BaseTextEnv. This block documents the shape.

MessageType = dict[str, str]
ConversationType = list[MessageType]


class BaseTextEnvStepOutput(dict):
    """Same shape as skyrl_gym.envs.base_text_env.BaseTextEnvStepOutput."""
    # observations: ConversationType
    # reward: float
    # done: bool
    # metadata: dict[str, Any]
    # postprocessed_action: str | None


# ============== adapter =================================================

@dataclass
class TreeEnvBaseTextEnv:
    """SkyRL `BaseTextEnv`-compatible wrapper around the TreeEnv controller.

    Each instance owns one env-instance on the controller for its
    lifetime. `step()` dispatches the agent's action through MCP and
    snapshots automatically; `branch()` is a TreeEnv-only extension
    that returns a sibling env wound forward to the same state.
    """

    controller_url: str = "http://127.0.0.1:8000"
    bundle_path: str = "/var/lib/treeenv/bundles/test"
    from_snapshot: str | None = None
    """If set, this env branches from the given snapshot instead of
    creating a fresh root."""
    tool: str = "execute_command"
    """Default MCP tool to call. Override `parse_action` for richer
    parsing."""
    system_prompt: str | None = None
    """First message in the conversation if not None."""
    max_turns: int = 10
    timeout_s: float = 60.0
    lazy_pages: bool = False

    # Runtime state (post-init).
    _client: httpx.Client | None = field(default=None, init=False, repr=False)
    _env_id: str | None = field(default=None, init=False, repr=False)
    _conversation: ConversationType = field(default_factory=list, init=False, repr=False)
    _turn_count: int = field(default=0, init=False, repr=False)
    _last_snapshot: str | None = field(default=None, init=False, repr=False)

    # ----- lifecycle --------------------------------------------------

    def init(self, prompt: ConversationType) -> tuple[ConversationType, dict[str, Any]]:
        """Create the underlying env-instance on the controller, set up
        the initial conversation, and return it. Matches SkyRL's
        `BaseTextEnv.init` signature."""
        self._client = httpx.Client(timeout=self.timeout_s)
        body: dict[str, Any] = {"lazy_pages": self.lazy_pages}
        if self.from_snapshot is not None:
            body["from_snapshot"] = self.from_snapshot
        else:
            body["bundle_path"] = self.bundle_path
        r = self._client.post(f"{self.controller_url}/env-instance", json=body)
        r.raise_for_status()
        env = r.json()
        self._env_id = env["env_id"]
        self._last_snapshot = env["root_snapshot_id"]

        msgs: ConversationType = []
        if self.system_prompt is not None:
            msgs.append({"role": "system", "content": self.system_prompt})
        msgs.extend(prompt)
        self._conversation = list(msgs)
        return list(self._conversation), {
            "env_id": self._env_id,
            "root_snapshot_id": env["root_snapshot_id"],
        }

    def close(self) -> None:
        """Destroy the env-instance and close the HTTP client."""
        if self._client is None or self._env_id is None:
            return
        try:
            self._client.delete(
                f"{self.controller_url}/env-instance/{self._env_id}", timeout=30
            )
        except Exception:
            pass
        try:
            self._client.close()
        except Exception:
            pass
        self._client = None
        self._env_id = None

    # ----- the SkyRL step contract -----------------------------------

    def step(self, action: str) -> BaseTextEnvStepOutput:
        """Run one environment step. `action` is the LLM's raw output
        string. We parse a tool call out of it, dispatch via MCP, append
        the result to the conversation, and return the SkyRL-shaped output."""
        if self._client is None or self._env_id is None:
            raise RuntimeError("step() called before init()")
        self._conversation.append({"role": "assistant", "content": action})
        self._turn_count += 1

        tool_name, args = self.parse_action(action)
        tool_result, snap_id = self._call_tool(tool_name, args)
        self._last_snapshot = snap_id

        obs_text = self.format_tool_result(tool_name, tool_result)
        observation_msg = {"role": "user", "content": obs_text}
        self._conversation.append(observation_msg)

        done = self._turn_count >= self.max_turns or self._is_terminal(tool_result)
        reward = self.compute_reward(tool_name, tool_result) if done else 0.0
        return BaseTextEnvStepOutput({
            "observations": [observation_msg],
            "reward": reward,
            "done": done,
            "metadata": {
                "snapshot_id": snap_id,
                "env_id": self._env_id,
                "turn": self._turn_count,
                "tool_name": tool_name,
            },
            "postprocessed_action": None,
        })

    # ----- TreeEnv-only extension ------------------------------------

    def branch(self, lazy_pages: bool | None = None) -> "TreeEnvBaseTextEnv":
        """Fork a new env-instance from the current snapshot. The new
        env's conversation starts as a copy of the current one; the new
        env-instance is independent on the controller side (its own
        CRIU-restored process)."""
        if self._last_snapshot is None:
            raise RuntimeError("no snapshot yet — call init() then step() at least once")
        sibling = TreeEnvBaseTextEnv(
            controller_url=self.controller_url,
            from_snapshot=self._last_snapshot,
            tool=self.tool,
            system_prompt=self.system_prompt,
            max_turns=self.max_turns,
            timeout_s=self.timeout_s,
            lazy_pages=self.lazy_pages if lazy_pages is None else lazy_pages,
        )
        sibling.init([])
        # Carry the conversation history over so the LLM has full context.
        sibling._conversation = list(self._conversation)
        sibling._turn_count = self._turn_count
        return sibling

    # ----- overridable hooks -----------------------------------------

    def parse_action(self, action: str) -> tuple[str, dict[str, Any]]:
        """Extract (tool_name, args) from the LLM's raw output.

        Default parser supports three formats:
          1. JSON object: {"tool": "name", "args": {...}}
          2. JSON in a ```json fenced block.
          3. Bare text: treats `action` as the `command` arg of the
             configured default `tool`.

        Override this method for richer formats (XML, OpenAI tool-call,
        etc.)."""
        s = action.strip()
        # Try a fenced ```json block first.
        m = re.search(r"```json\s*(\{.*?\})\s*```", s, re.DOTALL)
        candidate = m.group(1) if m else s
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict) and "tool" in obj:
                return obj["tool"], obj.get("args", {})
        except json.JSONDecodeError:
            pass
        return self.tool, {"command": s}

    def format_tool_result(self, tool_name: str, tool_result: Any) -> str:
        """Render the tool result as a user-role message. Default is
        compact JSON. Override for custom rendering."""
        if isinstance(tool_result, str):
            return tool_result
        try:
            return json.dumps(tool_result, ensure_ascii=False)
        except (TypeError, ValueError):
            return repr(tool_result)

    def compute_reward(self, tool_name: str, tool_result: Any) -> float:
        """Return the terminal reward when the episode ends. Default 0.0;
        override to plug in a task-specific reward (or call
        `POST /env-instance/{id}/mcp call_reward` if your env registered
        a `@register_reward`)."""
        return 0.0

    def _is_terminal(self, tool_result: Any) -> bool:
        """Per-step terminal predicate. Default: never terminal until
        max_turns. Override for tasks with explicit done conditions."""
        return False

    # ----- internal --------------------------------------------------

    def _call_tool(self, name: str, args: dict) -> tuple[Any, str]:
        """MCP tools/call. Returns (tool_result, new_snapshot_id)."""
        assert self._client is not None and self._env_id is not None
        body = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": dict(args)},
        }
        r = self._client.post(
            f"{self.controller_url}/env-instance/{self._env_id}/mcp",
            json=body, timeout=self.timeout_s,
        )
        r.raise_for_status()
        out = r.json()
        if "error" in out:
            raise RuntimeError(f"mcp error: {out['error']}")
        res = out["result"]
        return res.get("result") if "result" in res else res, res["snapshot_id"]
