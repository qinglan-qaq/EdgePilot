"""Sandbox tool registry for the production runtime (spec §10.2, Task 3).

The registry is the runtime's ``tools`` seam: it advertises ``harness.*`` tools
and executes them through the engine-backed workspace/sandbox ports.  Unknown
tools fail closed instead of fabricating success.
"""

from __future__ import annotations

import base64
import shlex
from pathlib import PurePosixPath
from typing import Any

from runtime.models import ToolContext, ToolResult, ToolSpec

_DEFAULT_EXEC_TIMEOUT_S = 60.0


def _payload(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value


def _safe_relative(path: Any) -> str:
    if not isinstance(path, str) or not path.strip():
        raise ValueError("path is required")
    normalized = path.replace("\\", "/")
    pure = PurePosixPath(normalized)
    if pure.is_absolute() or any(part == ".." for part in pure.parts):
        raise ValueError("path must stay inside the workspace")
    relative = pure.as_posix()
    if relative in ("", "."):
        raise ValueError("path must name a file")
    return relative


_TOOL_SPECS = [
    ToolSpec(
        name="harness.exec",
        description="Run a command inside the run's workspace sandbox.",
        input_schema={
            "type": "object",
            "properties": {
                "cmd": {
                    "type": ["string", "array"],
                    "description": "Command string or argv list.",
                },
                "timeout_sec": {"type": "number"},
                "cwd": {"type": "string"},
                "env": {"type": "object"},
            },
            "required": ["cmd"],
        },
        side_effect=True,
        mutating=True,
    ),
    ToolSpec(
        name="harness.write_file",
        description="Write a file under the workspace root.",
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
        side_effect=True,
        mutating=True,
    ),
    ToolSpec(
        name="harness.read_file",
        description="Read a file under the workspace root.",
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
        idempotent=True,
    ),
    ToolSpec(
        name="harness.checkpoint",
        description="Create a workspace checkpoint for the current step.",
        input_schema={"type": "object", "properties": {}},
        idempotent=True,
    ),
    ToolSpec(
        name="harness.rollback",
        description="Roll the workspace back to a checkpoint step.",
        input_schema={
            "type": "object",
            "properties": {"step_id": {"type": "string"}},
            "required": ["step_id"],
        },
        side_effect=True,
        mutating=True,
    ),
]


class SandboxToolRegistry:
    """Runtime tool seam backed by an engine workspace and sandbox."""

    def __init__(self, workspace: Any, sandbox: Any, *, workspace_id: str) -> None:
        self.workspace = workspace
        self.sandbox = sandbox
        self.workspace_id = workspace_id

    async def list_tools(self, agent_tools: Any = None) -> list[ToolSpec]:
        return list(_TOOL_SPECS)

    async def execute(
        self, name: str, args: dict | None, ctx: ToolContext
    ) -> ToolResult:
        args = args or {}
        try:
            if name == "harness.exec":
                return await self._exec(args)
            if name == "harness.write_file":
                return await self._write_file(args)
            if name == "harness.read_file":
                return await self._read_file(args)
            if name == "harness.checkpoint":
                return await self._checkpoint(ctx)
            if name == "harness.rollback":
                return await self._rollback(args)
        except Exception as exc:  # noqa: BLE001 - tool errors are observations
            return ToolResult(
                ok=False,
                error_code="execution_failed",
                error={
                    "type": type(exc).__name__,
                    "message": str(exc),
                },
            )
        return ToolResult(ok=False, error_code="tool_not_found")

    async def _exec(self, args: dict) -> ToolResult:
        payload = _payload(
            await self.sandbox.exec_command(
                args["cmd"],
                float(args.get("timeout_sec", _DEFAULT_EXEC_TIMEOUT_S)),
                cwd=args.get("cwd"),
                env=args.get("env"),
            )
        )
        exit_code = (
            payload.get("exit_code") if isinstance(payload, dict) else None
        )
        ok = exit_code == 0
        return ToolResult(
            ok=ok,
            data=payload,
            error_code=None if ok else "exec_failed",
            error=None if ok else {"exit_code": exit_code},
        )

    async def _write_file(self, args: dict) -> ToolResult:
        relative = _safe_relative(args["path"])
        content = args.get("content", "")
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
        parent = PurePosixPath(relative).parent.as_posix()
        script = (
            f"mkdir -p -- {shlex.quote(parent)} && "
            f"printf %s {encoded} | base64 -d > {shlex.quote(relative)}"
        )
        payload = _payload(
            await self.sandbox.exec_command(
                ["sh", "-c", script], _DEFAULT_EXEC_TIMEOUT_S
            )
        )
        exit_code = (
            payload.get("exit_code") if isinstance(payload, dict) else None
        )
        ok = exit_code == 0
        return ToolResult(
            ok=ok,
            data={
                "path": relative,
                "bytes": len(content.encode("utf-8")),
                "exec": payload,
            },
            error_code=None if ok else "exec_failed",
            error=None if ok else {"exit_code": exit_code},
        )

    async def _read_file(self, args: dict) -> ToolResult:
        relative = _safe_relative(args["path"])
        payload = _payload(
            await self.sandbox.exec_command(
                ["sh", "-c", f"cat -- {shlex.quote(relative)}"],
                _DEFAULT_EXEC_TIMEOUT_S,
            )
        )
        exit_code = (
            payload.get("exit_code") if isinstance(payload, dict) else None
        )
        ok = exit_code == 0
        data = {
            "path": relative,
            "content": (
                payload.get("stdout") if isinstance(payload, dict) else None
            ),
            "exec": payload,
        }
        return ToolResult(
            ok=ok,
            data=data,
            error_code=None if ok else "exec_failed",
            error=None if ok else {"exit_code": exit_code},
        )

    async def _checkpoint(self, ctx: ToolContext) -> ToolResult:
        value = await self.workspace.create_checkpoint(ctx.step_id)
        return ToolResult(ok=True, data=_payload(value))

    async def _rollback(self, args: dict) -> ToolResult:
        value = await self.workspace.rollback_to_step(args["step_id"])
        return ToolResult(ok=True, data=_payload(value))


__all__ = ["SandboxToolRegistry"]
