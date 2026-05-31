"""HTTP surfaces over Controller.

Three surfaces, one app:
  - AEnv control plane:  POST/GET/DELETE /env-instance, /env-instance/:id/health
  - AEnv MCP per inst.:  POST /env-instance/:id/mcp (JSON-RPC 2.0)
  - TreeEnv extensions:  POST /env-instance/:id/snapshot, GET /snapshot/:id,
                         DELETE /snapshot/:id, GET /tree
"""

from __future__ import annotations

import logging
import time
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .controller import Controller, ControllerError

log = logging.getLogger("treeenv.api")


# ---------------- request / response shapes ----------------

class CreateEnvBody(BaseModel):
    bundle_path: str | None = None
    from_snapshot: str | None = Field(default=None, alias="from_snapshot")
    lazy_pages: bool = False


class CreateEnvResponse(BaseModel):
    env_id: str
    root_snapshot_id: str
    attach_path: str                     # host path to the env's PTY socket
    host_pid: int
    restore_ms: float | None = None      # populated when branching
    checkpoint_ms: float | None = None   # the initial dump after create/restore


class RestoreBody(BaseModel):
    """Restore from a snapshot. Sugar over POST /env-instance with
    from_snapshot set. Returns the attach socket path so callers can
    pipe a terminal straight into the restored env."""
    snapshot_id: str
    lazy_pages: bool = False


class SwitchBody(BaseModel):
    """Atomically dump from_env_id's state and restore from to_snapshot.
    The two CRIU subprocess calls run in parallel threads."""
    from_env_id: str
    to_snapshot: str
    lazy_pages: bool = False


class SwitchResponse(BaseModel):
    new_env_id: str
    new_root_snapshot_id: str
    old_leaf_snapshot_id: str
    attach_path: str
    dump_ms: float
    restore_ms: float
    post_restore_dump_ms: float
    parallel_wall_ms: float
    phases: dict[str, float] = {}     # diagnostic per-phase breakdown


class StepBody(BaseModel):
    """The RL-rollout primitive: 'run trace i's next tool call.'

    One call activates the target trace (dump whoever is live ‖ restore
    this trace, in parallel) and executes one tool on it, leaving the
    trace live with its dump DEFERRED (leader mode). This is the hot path
    of group-sampling RL: G rollouts generate in parallel on the
    inference server, but their tool calls land at different wall-clock
    times, so a single base image is time-multiplexed across branches —
    one /v1/step per tool call instead of a /v1/switch + /mcp round-trip
    pair.

    - to_snapshot: the trace's current leaf (where to resume it).
    - tool: {"name": ..., "arguments": {...}}.
    - from_env_id: the currently-live env to dump (None on the trace's
      first activation from the shared base — then we branch instead).
    - auto_snapshot: leave False for RL (defer the dump to the next
      switch-away, where it overlaps the next restore).
    """
    to_snapshot: str
    tool: dict[str, Any]
    from_env_id: str | None = None
    auto_snapshot: bool = False
    lazy_pages: bool = False


class StepResponse(BaseModel):
    env_id: str                              # the now-live trace's env
    leaf_snapshot_id: str                    # this trace's leaf after the step
    freed_leaf_snapshot_id: str | None       # the PREVIOUS trace's newly-persisted
                                             # leaf (the trainer records this as
                                             # that trace's resume point); None on
                                             # a cold/first activation
    result: dict[str, Any]                   # the tool result (shape per tool)
    attach_path: str
    exec_ms: float
    switch_ms: float | None = None           # parallel dump‖restore wall (warm path)
    restore_ms: float | None = None
    dump_ms: float | None = None
    # NOTE: the full sub-step breakdown of the switch is recorded to the
    # controller log on every switch (see Controller.switch_env), not carried
    # on this hot-path response. /v1/switch still returns it as `phases` for
    # deliberate diagnostics.


class PoolStepBody(BaseModel):
    """Warm-pool rollout step. The controller keeps up to `warm_slots`
    rollouts resident, so stepping a rollout you recently left (A↔B
    ping-pong) is a ~1 ms route, not a ~150 ms disk restore. A cold rollout
    is restored (evicting the LRU resident one via a background dump)."""
    rollout_id: str
    tool: dict[str, Any]
    base_snapshot: str | None = None     # required on the rollout's first activation
    bundle_path: str = ""
    auto_snapshot: bool = False
    lazy_pages: bool = False


class PoolStepResponse(BaseModel):
    rollout_id: str
    env_id: str
    status: str                          # warm_hit | cold_restore | cold_new
    result: dict[str, Any]
    leaf_snapshot_id: str
    exec_ms: float
    activate_ms: float                   # ~1 ms on a warm hit; restore time on a miss


class EnvInstanceView(BaseModel):
    env_id: str
    bundle_path: str
    root_snapshot_id: str
    branched_from: str | None
    leaf_snapshot_id: str | None
    host_pid: int | None
    attach_path: str | None
    created_at: str


class SnapshotView(BaseModel):
    id: str
    parent_id: str | None
    env_id: str
    kind: str
    dump_bytes: int
    created_at: str
    children: list[str] = []


class ExecShellArgs(BaseModel):
    command: str
    timeout: float = 30.0
    auto_snapshot: bool = True


class ExecPythonArgs(BaseModel):
    code: str
    timeout: float = 30.0
    auto_snapshot: bool = True


class JsonRpcRequest(BaseModel):
    jsonrpc: Literal["2.0"]
    id: int | str | None = None
    method: str
    params: dict[str, Any] | None = None


def _rpc_ok(req_id: int | str | None, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_err(req_id: int | str | None, code: int, message: str, data: Any = None) -> dict:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


async def _dispatch_tool(controller: Controller, env_id: str, tool: dict,
                         auto_snapshot: bool):
    """Run one tool (exec_shell/exec_python/user tool) on a live env and return
    (turn_result, result_dict). Raises HTTPException on bad input/controller
    errors. Shared by /v1/step and /v1/pool_step."""
    name = tool.get("name")
    if not name:
        raise HTTPException(422, "tool.name is required")
    args = dict(tool.get("arguments") or {})
    try:
        if name == "exec_shell":
            t = await controller.exec_shell(env_id, args["command"],
                args.get("timeout", 30.0), auto_snapshot=auto_snapshot)
            return t, {"stdout": t.stdout, "stderr": t.stderr, "exit_code": t.exit_code}
        if name == "exec_python":
            t = await controller.exec_python(env_id, args["code"],
                args.get("timeout", 30.0), auto_snapshot=auto_snapshot)
            return t, {"stdout": t.stdout, "stderr": t.stderr,
                       "error": t.error, "vars": t.vars}
        timeout = args.pop("timeout", 30.0)
        t = await controller.call_user_tool(env_id, name, args, timeout=timeout,
                                            auto_snapshot=auto_snapshot)
        return t, {"result": t.tool_result, "stdout": t.stdout,
                   "stderr": t.stderr, "error": t.error}
    except KeyError as e:
        raise HTTPException(422, f"missing tool argument: {e}")
    except ControllerError as e:
        raise HTTPException(400, str(e))


# ---------------- app factory ----------------

def make_app(controller: Controller) -> FastAPI:
    app = FastAPI(title="TreeEnv Controller", version="0.0.1")

    # ============ AEnv control plane ============

    @app.post("/env-instance", response_model=CreateEnvResponse)
    async def create_env(body: CreateEnvBody) -> CreateEnvResponse:
        if body.from_snapshot is None and not body.bundle_path:
            raise HTTPException(400, "either bundle_path or from_snapshot is required")
        try:
            result = await controller.create_env(
                bundle_path=body.bundle_path or "",
                from_snapshot=body.from_snapshot,
                lazy_pages=body.lazy_pages,
            )
        except ControllerError as e:
            raise HTTPException(400, str(e))
        live = controller.live[result.env.id]
        return CreateEnvResponse(
            env_id=result.env.id,
            root_snapshot_id=result.snapshot.id,
            attach_path=controller.attach_path(result.env.id),
            host_pid=live.host_pid,
            restore_ms=result.restore_ms,
            checkpoint_ms=result.checkpoint_ms,
        )

    @app.post("/v1/restore", response_model=CreateEnvResponse)
    async def restore(body: RestoreBody) -> CreateEnvResponse:
        """Restore a fresh env-instance from a snapshot and return the
        attach socket path. This is the "give me a live env at this state,
        right now" entry point."""
        try:
            result = await controller.create_env(
                bundle_path="", from_snapshot=body.snapshot_id,
                lazy_pages=body.lazy_pages,
            )
        except ControllerError as e:
            raise HTTPException(404, str(e))
        live = controller.live[result.env.id]
        return CreateEnvResponse(
            env_id=result.env.id,
            root_snapshot_id=result.snapshot.id,
            attach_path=controller.attach_path(result.env.id),
            host_pid=live.host_pid,
            restore_ms=result.restore_ms,
            checkpoint_ms=result.checkpoint_ms,
        )

    @app.get("/env-instance/{env_id}", response_model=EnvInstanceView)
    def get_env(env_id: str) -> EnvInstanceView:
        env = controller.get_env(env_id)
        if env is None:
            raise HTTPException(404, "env-instance not found")
        live = controller.live.get(env_id)
        return EnvInstanceView(
            env_id=env.id,
            bundle_path=env.bundle_path,
            root_snapshot_id=env.root_snapshot_id,
            branched_from=env.branched_from,
            leaf_snapshot_id=live.leaf_snapshot_id if live else None,
            host_pid=live.host_pid if live else None,
            attach_path=controller.attach_path(env.id) if live else None,
            created_at=env.created_at,
        )

    @app.get("/env-instance/{env_id}/health")
    def health(env_id: str) -> dict:
        return controller.health(env_id)

    @app.delete("/env-instance/{env_id}", status_code=204)
    async def destroy_env(env_id: str) -> None:
        await controller.destroy_env(env_id)

    @app.post("/v1/switch", response_model=SwitchResponse)
    async def switch(body: SwitchBody) -> SwitchResponse:
        try:
            r = await controller.switch_env(
                from_env_id=body.from_env_id,
                to_snapshot=body.to_snapshot,
                lazy_pages=body.lazy_pages,
            )
        except ControllerError as e:
            raise HTTPException(400, str(e))
        return SwitchResponse(
            new_env_id=r.new_env.id,
            new_root_snapshot_id=r.new_root_snapshot.id,
            old_leaf_snapshot_id=r.old_leaf_snapshot.id,
            attach_path=controller.attach_path(r.new_env.id),
            dump_ms=r.dump_ms,
            restore_ms=r.restore_ms,
            post_restore_dump_ms=r.post_restore_dump_ms,
            parallel_wall_ms=r.parallel_wall_ms,
            phases=controller._switch_phase_ms,
        )

    @app.post("/v1/step", response_model=StepResponse)
    async def step(body: StepBody) -> StepResponse:
        """Activate a trace (switch-or-branch) and run one tool on it, in
        one call. The RL rollout hot path — see StepBody."""
        switch_ms = restore_ms = dump_ms = None
        freed_leaf: str | None = None

        # Phase 1 — make the target trace live. A non-empty from_env_id that
        # isn't actually live is a caller error (stale handle / wrong id) —
        # 400 it loudly, exactly like /v1/switch, rather than silently
        # branching a fresh env and losing the freed-leaf signal.
        if body.from_env_id and not controller.live.get(body.from_env_id):
            raise HTTPException(400, f"from_env not live: {body.from_env_id}")
        if body.from_env_id:
            # Warm: dump the currently-live trace ‖ restore this one.
            try:
                sw = await controller.switch_env(
                    from_env_id=body.from_env_id,
                    to_snapshot=body.to_snapshot,
                    lazy_pages=body.lazy_pages,
                )
            except ControllerError as e:
                raise HTTPException(400, str(e))
            env_id = sw.new_env.id
            freed_leaf = sw.old_leaf_snapshot.id
            switch_ms, restore_ms, dump_ms = (
                sw.parallel_wall_ms, sw.restore_ms, sw.dump_ms)
        else:
            # Cold: first activation of this trace from its snapshot.
            try:
                cr = await controller.create_env(
                    bundle_path="", from_snapshot=body.to_snapshot,
                    lazy_pages=body.lazy_pages,
                )
            except ControllerError as e:
                raise HTTPException(404, str(e))
            env_id = cr.env.id
            restore_ms, dump_ms = cr.restore_ms, cr.checkpoint_ms

        # Phase 2 — execute one tool (leader mode by default → dump deferred).
        name = body.tool.get("name")
        if not name:
            raise HTTPException(422, "tool.name is required")
        args = dict(body.tool.get("arguments") or {})
        try:
            if name == "exec_shell":
                t = await controller.exec_shell(
                    env_id, args["command"], args.get("timeout", 30.0),
                    auto_snapshot=body.auto_snapshot)
                result: dict[str, Any] = {"stdout": t.stdout, "stderr": t.stderr,
                                          "exit_code": t.exit_code}
            elif name == "exec_python":
                t = await controller.exec_python(
                    env_id, args["code"], args.get("timeout", 30.0),
                    auto_snapshot=body.auto_snapshot)
                result = {"stdout": t.stdout, "stderr": t.stderr,
                          "error": t.error, "vars": t.vars}
            else:
                timeout = args.pop("timeout", 30.0)
                t = await controller.call_user_tool(
                    env_id, name, args, timeout=timeout,
                    auto_snapshot=body.auto_snapshot)
                result = {"result": t.tool_result, "stdout": t.stdout,
                          "stderr": t.stderr, "error": t.error}
        except KeyError as e:
            raise HTTPException(422, f"missing tool argument: {e}")
        except ControllerError as e:
            raise HTTPException(400, str(e))

        return StepResponse(
            env_id=env_id,
            leaf_snapshot_id=t.snapshot_id,
            freed_leaf_snapshot_id=freed_leaf,
            result=result,
            attach_path=controller.attach_path(env_id),
            exec_ms=t.exec_ms,
            switch_ms=switch_ms, restore_ms=restore_ms, dump_ms=dump_ms,
        )

    @app.post("/v1/pool_step", response_model=PoolStepResponse)
    async def pool_step(body: PoolStepBody) -> PoolStepResponse:
        """Warm-pool rollout step: activate the rollout (warm route or cold
        restore w/ LRU eviction) and run one tool. See PoolStepBody."""
        t0 = time.monotonic()
        try:
            env_id, status = await controller.pool_activate(
                body.rollout_id, base_snapshot=body.base_snapshot,
                bundle_path=body.bundle_path, lazy_pages=body.lazy_pages)
        except ControllerError as e:
            raise HTTPException(400, str(e))
        activate_ms = (time.monotonic() - t0) * 1000
        # The rollout is pinned (non-evictable) by pool_activate; release it
        # once the tool dispatch finishes so a concurrent activation can't
        # evict the env mid-dispatch.
        try:
            t, result = await _dispatch_tool(controller, env_id, body.tool,
                                             body.auto_snapshot)
        finally:
            controller.pool_release(body.rollout_id)
        return PoolStepResponse(
            rollout_id=body.rollout_id, env_id=env_id, status=status,
            result=result, leaf_snapshot_id=t.snapshot_id,
            exec_ms=t.exec_ms, activate_ms=activate_ms,
        )

    # ============ TreeEnv extensions ============

    @app.post("/env-instance/{env_id}/snapshot")
    async def snapshot(env_id: str) -> dict:
        try:
            snap = await controller.snapshot(env_id)
        except ControllerError as e:
            raise HTTPException(400, str(e))
        return {"snapshot_id": snap.id, "dump_bytes": snap.dump_bytes,
                "checkpoint_ms": controller._last_dump_ms}

    @app.get("/snapshot/{snap_id}", response_model=SnapshotView)
    def get_snapshot(snap_id: str) -> SnapshotView:
        snap = controller.get_snapshot(snap_id)
        if snap is None:
            raise HTTPException(404, "snapshot not found")
        return SnapshotView(
            id=snap.id, parent_id=snap.parent_id, env_id=snap.env_id,
            kind=snap.kind, dump_bytes=snap.dump_bytes, created_at=snap.created_at,
            children=[c.id for c in controller.children_of(snap.id)],
        )

    @app.delete("/snapshot/{snap_id}", status_code=204)
    async def delete_snapshot(snap_id: str) -> None:
        try:
            await controller.delete_snapshot(snap_id)
        except ControllerError as e:
            raise HTTPException(409, str(e))

    @app.get("/tree")
    def tree() -> dict:
        return controller.tree()

    # ============ AEnv MCP (JSON-RPC 2.0 over HTTP) ============

    TOOLS = {
        "exec_shell": {
            "description": "Execute a shell command inside the env-instance "
                           "as a fresh child of the sentinel (Mode 1 style). "
                           "Returns stdout/stderr/exit_code. State is "
                           "snapshotted automatically after the command runs.",
            "schema": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout": {"type": "number", "default": 30},
                },
                "required": ["command"],
            },
        },
        "exec_python": {
            "description": "Send a Python code fragment to the env-instance's "
                           "long-running Python interpreter sentinel (Mode 2). "
                           "The code runs in a persistent global namespace; "
                           "variables created in one call are visible in the "
                           "next. The interpreter itself is checkpointed by "
                           "CRIU, so its state survives restore/branch.",
            "schema": {
                "type": "object",
                "properties": {
                    "code": {"type": "string"},
                    "timeout": {"type": "number", "default": 30},
                },
                "required": ["code"],
            },
        },
    }

    @app.post("/env-instance/{env_id}/mcp")
    async def mcp(env_id: str, req: JsonRpcRequest) -> JSONResponse:
        rid = req.id
        params = req.params or {}

        if req.method == "tools/list":
            # Built-in tools + whatever the env's sentinel has registered.
            tools = [{"name": k, "description": v["description"]}
                     for k, v in TOOLS.items()]
            try:
                user_tools = await controller.list_user_tools(env_id)
                tools.extend({"name": t["name"],
                              "description": t.get("description", "")}
                             for t in user_tools)
            except ControllerError:
                pass  # env may be gone — just return built-ins
            return JSONResponse(_rpc_ok(rid, {"tools": tools}))

        if req.method == "tools/schema":
            schemas = {k: v["schema"] for k, v in TOOLS.items()}
            try:
                user_tools = await controller.list_user_tools(env_id)
                for t in user_tools:
                    schemas[t["name"]] = t.get("inputSchema", {})
            except ControllerError:
                pass
            return JSONResponse(_rpc_ok(rid, schemas))

        if req.method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            if name == "exec_shell":
                try:
                    parsed = ExecShellArgs(**args)
                except Exception as e:
                    return JSONResponse(_rpc_err(rid, -32602, f"invalid params: {e}"))
                try:
                    turn = await controller.exec_shell(
                        env_id, parsed.command, parsed.timeout,
                        auto_snapshot=parsed.auto_snapshot,
                    )
                except ControllerError as e:
                    return JSONResponse(_rpc_err(rid, -32000, str(e)))
                return JSONResponse(_rpc_ok(rid, {
                    "stdout": turn.stdout,
                    "stderr": turn.stderr,
                    "exit_code": turn.exit_code,
                    "snapshot_id": turn.snapshot_id,
                    "timings": {
                        "exec_ms": turn.exec_ms,
                        "checkpoint_ms": turn.checkpoint_ms,
                    },
                    "dump_bytes": turn.dump_bytes,
                }))
            if name == "exec_python":
                try:
                    parsed = ExecPythonArgs(**args)
                except Exception as e:
                    return JSONResponse(_rpc_err(rid, -32602, f"invalid params: {e}"))
                try:
                    turn = await controller.exec_python(
                        env_id, parsed.code, parsed.timeout,
                        auto_snapshot=parsed.auto_snapshot,
                    )
                except ControllerError as e:
                    return JSONResponse(_rpc_err(rid, -32000, str(e)))
                return JSONResponse(_rpc_ok(rid, {
                    "stdout": turn.stdout,
                    "stderr": turn.stderr,
                    "error": turn.error,
                    "vars": turn.vars,
                    "snapshot_id": turn.snapshot_id,
                    "timings": {
                        "exec_ms": turn.exec_ms,
                        "checkpoint_ms": turn.checkpoint_ms,
                    },
                    "dump_bytes": turn.dump_bytes,
                }))
            # Fall through to user-registered tool dispatch. Pull control
            # kwargs out of args before forwarding.
            auto_snap = args.pop("auto_snapshot", True)
            timeout = args.pop("timeout", 30.0) if "timeout" in args else 30.0
            try:
                turn = await controller.call_user_tool(
                    env_id, name, args, timeout=timeout,
                    auto_snapshot=auto_snap,
                )
            except ControllerError as e:
                return JSONResponse(_rpc_err(rid, -32601, str(e)))
            return JSONResponse(_rpc_ok(rid, {
                "result": turn.tool_result,
                "stdout": turn.stdout,
                "stderr": turn.stderr,
                "error": turn.error,
                "snapshot_id": turn.snapshot_id,
                "timings": {
                    "exec_ms": turn.exec_ms,
                    "checkpoint_ms": turn.checkpoint_ms,
                },
                "dump_bytes": turn.dump_bytes,
            }))

        return JSONResponse(_rpc_err(rid, -32601, f"unknown method: {req.method}"))

    return app


# ---------------- uvicorn entry ----------------

def main() -> None:
    import os
    import uvicorn
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    kw = {}
    if "TREEENV_WARM_SLOTS" in os.environ:
        kw["warm_slots"] = int(os.environ["TREEENV_WARM_SLOTS"])
    if os.environ.get("TREEENV_FS_ISOLATION") == "0":
        kw["fs_isolation"] = False
    controller = Controller(**kw)
    app = make_app(controller)
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="info")


if __name__ == "__main__":
    main()
