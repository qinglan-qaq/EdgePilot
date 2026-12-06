"""``harness.*`` 工具与 checkpoint 门禁。

门禁按固定顺序执行（P5 全局约束）：工具存在 → Agent 绑定 → 权限上限 →
入参 schema → workspace 租约 → pre-call checkpoint → 执行 → 出参 schema →
失败回滚。任何一步失败都以 ``ToolExecutionError`` 的结构化错误码返回，
checkpoint 失败时工具绝不执行（fail closed）。

Sandbox / Snapshot 都是端口（port），本模块只依赖它们的公开方法：
``exec_command``、``create_checkpoint``、``rollback_to_step``。真实实现由
workspace 适配层注入；测试使用内存替身。
"""

from __future__ import annotations

import asyncio
import base64
import re
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from app.core.tenancy import current_tenant_id_or_none
from app.tools.executor import ToolExecutionError
from app.tools.registry import ToolContext, ToolRegistry, ToolSpec
from app.tools.schema import validate as validate_schema

# 与 registry 保持一致的宽松度排序；admin 为平台运维保留。
_SCOPE_RANK = {"read": 0, "write": 1, "admin": 2, "approval_required": 3}
_DENIED_SCOPES = {"denied", "forbidden", "blocked"}

# 只有真正修改 workspace 的工具需要 pre-call checkpoint。rollback 本身是
# 恢复操作，checkpoint 不需要 pre-checkpoint。
_PRE_CHECKPOINT_TOOLS = frozenset({"harness.exec", "harness.write_file"})
_NO_PRE_CHECKPOINT = frozenset({"harness.checkpoint", "harness.rollback"})

_DEFAULT_EXEC_TIMEOUT_SEC = 30.0
_IO_TIMEOUT_SEC = 30.0
_ABS_PATH_RE = re.compile(r"^[A-Za-z]:")

_EXEC_INPUT_SCHEMA: dict = {
    "type": "object",
    "required": ["cmd"],
    "properties": {
        "cmd": {
            "type": ["string", "array"],
            "items": {"type": "string"},
            "minItems": 1,
        },
        "timeout_sec": {"type": "number", "minimum": 1, "maximum": 600},
        "cwd": {"type": ["string", "null"]},
        "env": {
            "type": ["object", "null"],
            "additionalProperties": {"type": ["string", "null"]},
        },
    },
    "additionalProperties": False,
}

_EXEC_OUTPUT_SCHEMA: dict = {
    "type": "object",
    "required": ["exit_code", "stdout", "stderr", "timed_out"],
    "properties": {
        "exit_code": {"type": "integer"},
        "stdout": {"type": "string"},
        "stderr": {"type": "string"},
        "timed_out": {"type": "boolean"},
    },
    "additionalProperties": False,
}

_WRITE_FILE_INPUT_SCHEMA: dict = {
    "type": "object",
    "required": ["path", "content"],
    "properties": {
        "path": {"type": "string", "minLength": 1},
        "content": {"type": "string"},
    },
    "additionalProperties": False,
}

_WRITE_FILE_OUTPUT_SCHEMA: dict = {
    "type": "object",
    "required": ["path", "bytes"],
    "properties": {
        "path": {"type": "string"},
        "bytes": {"type": "integer"},
    },
    "additionalProperties": False,
}

_READ_FILE_INPUT_SCHEMA: dict = {
    "type": "object",
    "required": ["path"],
    "properties": {"path": {"type": "string", "minLength": 1}},
    "additionalProperties": False,
}

_READ_FILE_OUTPUT_SCHEMA: dict = {
    "type": "object",
    "required": ["content"],
    "properties": {"content": {"type": "string"}},
    "additionalProperties": False,
}

_CHECKPOINT_INPUT_SCHEMA: dict = {
    "type": "object",
    "properties": {"step_id": {"type": "string", "minLength": 1}},
    "additionalProperties": False,
}

_CHECKPOINT_OUTPUT_SCHEMA: dict = {
    "type": "object",
    "required": ["step_id"],
    "properties": {"step_id": {"type": "string"}},
    "additionalProperties": False,
}

_ROLLBACK_INPUT_SCHEMA: dict = {
    "type": "object",
    "required": ["step_id"],
    "properties": {"step_id": {"type": "string", "minLength": 1}},
    "additionalProperties": False,
}

_ROLLBACK_OUTPUT_SCHEMA: dict = {
    "type": "object",
    "required": ["step_id", "rolled_back"],
    "properties": {
        "step_id": {"type": "string"},
        "rolled_back": {"type": "boolean"},
    },
    "additionalProperties": False,
}


@dataclass(frozen=True)
class _ToolDefinition:
    """门禁内部的工具定义；注册表与执行器共用同一份 schema。"""

    tool_id: str
    input_schema: dict
    output_schema: dict
    permission_scope: str
    side_effect: bool
    timeout_ms: int
    max_retries: int
    description: str


_DEFINITIONS: dict[str, _ToolDefinition] = {
    "harness.exec": _ToolDefinition(
        tool_id="harness.exec",
        input_schema=_EXEC_INPUT_SCHEMA,
        output_schema=_EXEC_OUTPUT_SCHEMA,
        permission_scope="write",
        side_effect=True,
        timeout_ms=610_000,
        max_retries=0,
        description="在 Harness workspace 沙箱内执行命令",
    ),
    "harness.write_file": _ToolDefinition(
        tool_id="harness.write_file",
        input_schema=_WRITE_FILE_INPUT_SCHEMA,
        output_schema=_WRITE_FILE_OUTPUT_SCHEMA,
        permission_scope="write",
        side_effect=True,
        timeout_ms=60_000,
        max_retries=0,
        description="将内容写入 workspace 内的相对路径",
    ),
    "harness.read_file": _ToolDefinition(
        tool_id="harness.read_file",
        input_schema=_READ_FILE_INPUT_SCHEMA,
        output_schema=_READ_FILE_OUTPUT_SCHEMA,
        permission_scope="read",
        side_effect=False,
        timeout_ms=60_000,
        max_retries=1,
        description="读取 workspace 内相对路径的文件内容",
    ),
    "harness.checkpoint": _ToolDefinition(
        tool_id="harness.checkpoint",
        input_schema=_CHECKPOINT_INPUT_SCHEMA,
        output_schema=_CHECKPOINT_OUTPUT_SCHEMA,
        permission_scope="write",
        side_effect=True,
        timeout_ms=30_000,
        max_retries=0,
        description="为当前 workspace 创建 checkpoint",
    ),
    "harness.rollback": _ToolDefinition(
        tool_id="harness.rollback",
        input_schema=_ROLLBACK_INPUT_SCHEMA,
        output_schema=_ROLLBACK_OUTPUT_SCHEMA,
        permission_scope="write",
        side_effect=True,
        timeout_ms=30_000,
        max_retries=0,
        description="回滚 workspace 到指定 checkpoint",
    ),
}

TOOL_IDS: tuple[str, ...] = tuple(_DEFINITIONS)


def _field(value: Any, name: str, default: Any = None) -> Any:
    """读取端口返回的 dict / 对象字段，缺省返回 ``default``。"""
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _error_label(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    return f"{type(exc).__name__}({code})" if code else type(exc).__name__


def _safe_relative_path(path: Any) -> str:
    """校验 workspace 内相对路径；非法时抛 ``invalid_arguments``。

    拒绝绝对路径（``/x``、``C:/x``）、``..`` 段、NUL 与任何反斜杠，
    避免路径穿越与 Windows/Unix shell 转义差异。
    """
    if not isinstance(path, str) or not path:
        raise ToolExecutionError("invalid_arguments", "path 必须是非空字符串")
    if "\x00" in path or "\\" in path:
        raise ToolExecutionError("invalid_arguments", "path 含非法字符")
    if path.startswith("/") or _ABS_PATH_RE.match(path):
        raise ToolExecutionError("invalid_arguments", "path 必须是相对路径")
    if any(part == ".." for part in path.split("/")):
        raise ToolExecutionError("invalid_arguments", "path 不允许包含 ..")
    return path


def _validate_tool_arguments(tool_id: str, args: dict) -> None:
    """schema 之外的语义校验；必须在 checkpoint 之前调用。"""
    if tool_id in {"harness.write_file", "harness.read_file"}:
        _safe_relative_path(args.get("path"))


class HarnessToolGate:
    """``harness.*`` 工具的执行门禁。

    Args:
        sandbox: 沙箱端口，提供 ``exec_command(cmd, timeout_sec, cwd=None, env=None)``。
        snapshots: 快照端口，提供 ``create_checkpoint(step_id)`` 与
            ``rollback_to_step(step_id)``。
        workspace_timeout_s: 获取进程内 workspace 租约的最长等待秒数；超时
            返回 ``workspace_busy``。

    门禁持有进程内 ``asyncio.Lock``（按 tenant + workspace 维度）与 pre-call
    checkpoint 缓存。同一 ``(tenant_id, workspace_id, step_id)`` 的重试会复用
    同一 checkpoint；成功或终态失败后清理缓存。
    """

    def __init__(
        self,
        sandbox: Any,
        snapshots: Any,
        *,
        workspace_timeout_s: float = 5.0,
    ) -> None:
        self.sandbox = sandbox
        self.snapshots = snapshots
        self.workspace_timeout_s = workspace_timeout_s
        self._locks: dict[tuple[uuid.UUID, str], asyncio.Lock] = {}
        self._checkpoints: dict[tuple[uuid.UUID, str, str], Any] = {}

    async def execute(
        self,
        tool_id: str,
        args: dict | None = None,
        ctx: ToolContext | None = None,
    ) -> dict:
        """按固定顺序执行一个 ``harness.*`` 工具并返回输出 dict。"""
        definition = _DEFINITIONS.get(tool_id)
        if definition is None:
            raise ToolExecutionError("tool_not_found", f"未知 harness 工具：{tool_id}")

        args = args or {}
        ctx = ctx or ToolContext()

        self._check_agent_binding(definition, ctx)
        self._check_permission_scope(definition, ctx)
        errors = validate_schema(args, definition.input_schema)
        if errors:
            raise ToolExecutionError(
                "invalid_arguments",
                f"工具 {tool_id} 入参校验失败",
                detail={"errors": errors[:20]},
            )
        _validate_tool_arguments(tool_id, args)

        workspace_id = ctx.workspace_id
        if not workspace_id:
            raise ToolExecutionError("permission_denied", "缺少 workspace_id，无法执行工具")

        # 租户是锁与 checkpoint 缓存的身份维度；缺失时 fail closed，避免跨租户
        # 复用同 workspace 的锁或 checkpoint。
        tenant_key = ctx.tenant_id or current_tenant_id_or_none()
        if tenant_key is None:
            raise ToolExecutionError("permission_denied", "缺少 tenant_id，无法执行工具")

        lock_key = (tenant_key, workspace_id)
        lock = self._locks.setdefault(lock_key, asyncio.Lock())
        try:
            await asyncio.wait_for(lock.acquire(), timeout=self.workspace_timeout_s)
        except TimeoutError as exc:  # asyncio.TimeoutError 在 3.11 即 TimeoutError
            raise ToolExecutionError(
                "workspace_busy", f"workspace {workspace_id} 正被其他调用占用"
            ) from exc

        try:
            return await self._execute_locked(
                tool_id, definition, args, ctx, workspace_id, tenant_key
            )
        finally:
            lock.release()

    # ------------------------------------------------------------ 门禁步骤

    @staticmethod
    def _check_agent_binding(definition: _ToolDefinition, ctx: ToolContext) -> None:
        if ctx.agent_tool_ids is not None and definition.tool_id not in ctx.agent_tool_ids:
            raise ToolExecutionError("permission_denied", "该 Agent 未绑定此工具")

    @staticmethod
    def _check_permission_scope(definition: _ToolDefinition, ctx: ToolContext) -> None:
        scope = definition.permission_scope or "read"
        if scope == "approval_required":
            raise ToolExecutionError("approval_required")
        if scope in _DENIED_SCOPES:
            raise ToolExecutionError("permission_denied", "工具自身权限被禁用")
        if ctx.permission_scope is None:
            return
        allowed_rank = _SCOPE_RANK.get(ctx.permission_scope)
        if allowed_rank is not None and _SCOPE_RANK.get(scope, 0) > allowed_rank:
            raise ToolExecutionError("permission_denied", "超出 Agent 权限范围")

    async def _execute_locked(
        self,
        tool_id: str,
        definition: _ToolDefinition,
        args: dict,
        ctx: ToolContext,
        workspace_id: str,
        tenant_key: uuid.UUID,
    ) -> dict:
        step_id = ctx.tool_call_id or ctx.idempotency_key
        needs_pre = tool_id in _PRE_CHECKPOINT_TOOLS
        checkpoint_key: tuple[uuid.UUID, str, str] | None = None

        if needs_pre:
            if not step_id:
                raise ToolExecutionError(
                    "invalid_arguments", "缺少 tool_call_id / idempotency_key，无法 checkpoint"
                )
            checkpoint_key = (tenant_key, workspace_id, step_id)
            if checkpoint_key not in self._checkpoints:
                try:
                    self._checkpoints[checkpoint_key] = await self.snapshots.create_checkpoint(
                        step_id
                    )
                except Exception as exc:  # noqa: BLE001 - 统一 fail closed
                    raise ToolExecutionError(
                        "checkpoint_failed",
                        f"checkpoint 创建失败：{_error_label(exc)}",
                        detail={"reason": _error_label(exc)},
                    ) from exc

        try:
            data = await self._dispatch(tool_id, args, ctx, step_id)
            output_errors = validate_schema(data, definition.output_schema)
            if output_errors:
                raise ToolExecutionError(
                    "invalid_output",
                    f"工具 {tool_id} 输出校验失败",
                    detail={"errors": output_errors[:20]},
                )
        except ToolExecutionError as exc:
            if needs_pre:
                await self._rollback(step_id, exc)
                if not exc.retryable:
                    self._checkpoints.pop(checkpoint_key, None)  # type: ignore[arg-type]
            raise
        except Exception as exc:  # noqa: BLE001 - 沙箱瞬时故障按可重试处理
            wrapped = ToolExecutionError(
                "exec_failed",
                f"工具 {tool_id} 执行异常：{type(exc).__name__}: {exc}",
                retryable=True,
            )
            if needs_pre:
                # 瞬时失败保留 checkpoint 缓存，供同一 tool_call_id 的重试复用。
                await self._rollback(step_id, wrapped)
            raise wrapped from exc
        else:
            if checkpoint_key is not None:
                self._checkpoints.pop(checkpoint_key, None)
            return data

    async def _rollback(self, step_id: str, error: ToolExecutionError) -> None:
        """失败后按 pre-call checkpoint 回滚一次；回滚失败只追加 detail。"""
        try:
            await self.snapshots.rollback_to_step(step_id)
        except Exception as exc:  # noqa: BLE001 - 保留原始错误码
            detail = dict(error.detail or {})
            detail["rollback_error"] = _error_label(exc)
            error.detail = detail

    # ------------------------------------------------------------ 工具实现

    async def _dispatch(
        self,
        tool_id: str,
        args: dict,
        ctx: ToolContext,
        step_id: str | None,
    ) -> dict:
        if tool_id == "harness.exec":
            return await self._exec(args)
        if tool_id == "harness.write_file":
            return await self._write_file(args)
        if tool_id == "harness.read_file":
            return await self._read_file(args)
        if tool_id == "harness.checkpoint":
            return await self._checkpoint(args, ctx, step_id)
        if tool_id == "harness.rollback":
            return await self._rollback_tool(args)
        raise ToolExecutionError("tool_not_found", f"未知 harness 工具：{tool_id}")

    async def _exec(self, args: dict) -> dict:
        timeout_sec = float(args.get("timeout_sec", _DEFAULT_EXEC_TIMEOUT_SEC))
        return await self._run_command(
            args["cmd"],
            timeout_sec,
            cwd=args.get("cwd"),
            env=args.get("env"),
        )

    async def _write_file(self, args: dict) -> dict:
        path = _safe_relative_path(args.get("path"))
        raw = args.get("content", "")
        encoded = base64.b64encode(raw.encode("utf-8")).decode("ascii")
        # 路径与内容都通过位置参数传入，脚本本身固定，避免 shell 注入。
        script = 'mkdir -p -- "$(dirname -- "$1")" && printf %s "$2" | base64 -d > "$1"'
        await self._run_command(
            ["sh", "-c", script, "sh", path, encoded],
            _IO_TIMEOUT_SEC,
        )
        return {"path": path, "bytes": len(raw.encode("utf-8"))}

    async def _read_file(self, args: dict) -> dict:
        path = _safe_relative_path(args.get("path"))
        result = await self._run_command(
            ["sh", "-c", 'cat -- "$1"', "sh", path],
            _IO_TIMEOUT_SEC,
        )
        return {"content": result["stdout"]}

    async def _checkpoint(
        self,
        args: dict,
        ctx: ToolContext,
        step_id: str | None,
    ) -> dict:
        resolved = args.get("step_id") or step_id
        if not resolved:
            raise ToolExecutionError(
                "invalid_arguments", "缺少 step_id / tool_call_id / idempotency_key"
            )
        try:
            await self.snapshots.create_checkpoint(resolved)
        except Exception as exc:  # noqa: BLE001
            raise ToolExecutionError(
                "checkpoint_failed",
                f"checkpoint 创建失败：{_error_label(exc)}",
                detail={"reason": _error_label(exc)},
            ) from exc
        return {"step_id": resolved}

    async def _rollback_tool(self, args: dict) -> dict:
        step_id = args["step_id"]
        try:
            await self.snapshots.rollback_to_step(step_id)
        except Exception as exc:  # noqa: BLE001
            raise ToolExecutionError(
                "rollback_failed",
                f"rollback 失败：{_error_label(exc)}",
                detail={"reason": _error_label(exc)},
            ) from exc
        return {"step_id": step_id, "rolled_back": True}

    async def _run_command(
        self,
        cmd: Any,
        timeout_sec: float,
        *,
        cwd: str | None = None,
        env: dict | None = None,
    ) -> dict:
        result = await self.sandbox.exec_command(
            cmd, timeout_sec, cwd=cwd, env=env
        )
        payload = {
            "exit_code": _field(result, "exit_code", 1),
            "stdout": _field(result, "stdout", "") or "",
            "stderr": _field(result, "stderr", "") or "",
            "timed_out": bool(_field(result, "timed_out", False)),
        }
        if payload["timed_out"]:
            raise ToolExecutionError(
                "exec_timeout", "Harness 命令执行超时", detail={"timed_out": True}
            )
        if payload["exit_code"] != 0:
            raise ToolExecutionError(
                "exec_failed",
                "Harness 命令执行失败",
                detail={"exit_code": payload["exit_code"], "stderr": payload["stderr"][:500]},
            )
        return payload


def _harness_audit_detail(
    spec: ToolSpec,
    ctx: ToolContext,
    args: dict,
    result: Any,
) -> dict:
    """只记工具名/step/workspace/耗时与结果，不落命令、文件内容或 env。"""
    return {
        "tool_id": spec.tool_id,
        "version": spec.version,
        "step_id": ctx.tool_call_id or ctx.idempotency_key,
        "workspace_id": ctx.workspace_id,
        "attempts": getattr(result, "attempts", None),
        "ok": getattr(result, "ok", None),
    }


def register_harness_tools(
    registry: ToolRegistry,
    gate: HarnessToolGate,
) -> list[ToolSpec]:
    """把 5 个 ``harness.*`` 工具注册进给定注册表并返回注册结果。

    写操作 ``max_retries=0``（副作用不可自动重放），读操作允许 1 次重试。
    注册本身不创建任何 sandbox / checkpoint，真实依赖由 ``gate`` 注入。

    P5-R1 (PARTIAL): 此函数当前没有生产调用者，默认工具注册表也不包含任何
    ``harness.*`` 工具；本函数不会自动注册，接线是后续独立任务。
    """
    specs: list[ToolSpec] = []
    for tool_id, definition in _DEFINITIONS.items():
        handler = _make_handler(tool_id, gate)
        specs.append(
            registry.register(
                tool_id,
                "1.0.0",
                definition.input_schema,
                definition.output_schema,
                handler,
                permission_scope=definition.permission_scope,
                timeout_ms=definition.timeout_ms,
                max_retries=definition.max_retries,
                side_effect=definition.side_effect,
                name=tool_id,
                description=definition.description,
                audit_builder=_harness_audit_detail,
            )
        )
    return specs


def _make_handler(tool_id: str, gate: HarnessToolGate) -> Callable[..., Any]:
    async def handler(args: dict, ctx: ToolContext | None = None) -> dict:
        return await gate.execute(tool_id, args, ctx)

    handler.__name__ = f"harness_{tool_id.rsplit('.', 1)[-1]}"
    return handler


__all__ = [
    "HarnessToolGate",
    "TOOL_IDS",
    "register_harness_tools",
]
