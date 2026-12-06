"""Harness 工具门禁：checkpoint 前置、失败回滚、权限与路径安全。

全部使用边界替身（FakeSandbox / FakeSnapshots），不启动真实沙箱、不写磁盘、
不发起 HTTP。测试只断言公开行为与端口调用，不比较真实时间。
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

from app.harness.tools import HarnessToolGate, register_harness_tools
from app.tools.executor import ToolExecutionError
from app.tools.registry import ToolContext, ToolRegistry, ToolResult


class FakeSandbox:
    """记录命令并返回固定 ExecResult 的沙箱替身。"""

    def __init__(
        self,
        *,
        exit_code: int = 0,
        stdout: str = "ok",
        stderr: str = "",
        timed_out: bool = False,
        fail_times: int = 0,
    ) -> None:
        self.commands: list[dict] = []
        self._exit_code = exit_code
        self._stdout = stdout
        self._stderr = stderr
        self._timed_out = timed_out
        self._fail_times = fail_times

    async def exec_command(self, cmd, timeout_sec, cwd=None, env=None):
        self.commands.append(
            {"cmd": cmd, "timeout_sec": timeout_sec, "cwd": cwd, "env": env}
        )
        if self._fail_times > 0:
            self._fail_times -= 1
            raise RuntimeError("transient sandbox failure")
        return {
            "exit_code": self._exit_code,
            "stdout": self._stdout,
            "stderr": self._stderr,
            "timed_out": self._timed_out,
        }


class FakeSnapshots:
    """记录 checkpoint / rollback 调用的快照替身。"""

    def __init__(self, *, fail: bool = False, rollback_fail: bool = False) -> None:
        self.created: list[str] = []
        self.rollbacks: list[str] = []
        self._fail = fail
        self._rollback_fail = rollback_fail

    async def create_checkpoint(self, step_id):
        self.created.append(step_id)
        if self._fail:
            raise RuntimeError("snapshot failure")
        return {"step_id": step_id}

    async def rollback_to_step(self, step_id):
        self.rollbacks.append(step_id)
        if self._rollback_fail:
            raise RuntimeError("rollback failure")
        return {"ok": True}


class GatedSnapshots(FakeSnapshots):
    """创建第 2 个 checkpoint 时点亮事件，供无 sleep 的并发断言使用。"""

    def __init__(self) -> None:
        super().__init__()
        self.second_checkpoint = asyncio.Event()

    async def create_checkpoint(self, step_id):
        result = await super().create_checkpoint(step_id)
        if len(self.created) >= 2:
            self.second_checkpoint.set()
        return result


class BlockingSandbox(FakeSandbox):
    """执行进入后阻塞，直到测试显式放行。"""

    def __init__(self, entered: asyncio.Event, release: asyncio.Event) -> None:
        super().__init__()
        self._entered = entered
        self._release = release

    async def exec_command(self, cmd, timeout_sec, cwd=None, env=None):
        self._entered.set()
        await self._release.wait()
        return await super().exec_command(cmd, timeout_sec, cwd=cwd, env=env)


@pytest.fixture
def ctx() -> ToolContext:
    return ToolContext(
        tenant_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        tool_call_id="tool-1",
        workspace_id="demo-ws",
        trace_id="tr-1",
    )


@pytest.fixture
def gate() -> HarnessToolGate:
    return HarnessToolGate(sandbox=FakeSandbox(), snapshots=FakeSnapshots())


@pytest.mark.asyncio
async def test_exec_runs_through_sandbox_and_checkpoints(ctx) -> None:
    sandbox = FakeSandbox(stdout="hello")
    snapshots = FakeSnapshots()
    gate = HarnessToolGate(sandbox=sandbox, snapshots=snapshots)

    result = await gate.execute("harness.exec", {"cmd": "echo hello"}, ctx)

    assert result["stdout"] == "hello"
    assert result["exit_code"] == 0
    assert sandbox.commands[0]["cmd"] == "echo hello"
    assert snapshots.created == ["tool-1"]
    assert snapshots.rollbacks == []


@pytest.mark.asyncio
async def test_checkpoint_failure_blocks_tool(ctx) -> None:
    sandbox = FakeSandbox()
    snapshots = FakeSnapshots(fail=True)
    gate = HarnessToolGate(sandbox=sandbox, snapshots=snapshots)

    with pytest.raises(ToolExecutionError) as exc:
        await gate.execute("harness.write_file", {"path": "a.txt", "content": "x"}, ctx)

    assert exc.value.code == "checkpoint_failed"
    assert sandbox.commands == []


@pytest.mark.asyncio
async def test_failed_exec_rolls_back_to_pre_call_checkpoint(ctx) -> None:
    sandbox = FakeSandbox(exit_code=1, stderr="boom")
    snapshots = FakeSnapshots()
    gate = HarnessToolGate(sandbox=sandbox, snapshots=snapshots)

    with pytest.raises(ToolExecutionError) as exc:
        await gate.execute("harness.exec", {"cmd": "false"}, ctx)

    assert exc.value.code == "exec_failed"
    assert snapshots.created == ["tool-1"]
    assert snapshots.rollbacks == ["tool-1"]


@pytest.mark.asyncio
async def test_agent_not_bound_is_denied_without_side_effects(ctx) -> None:
    sandbox = FakeSandbox()
    snapshots = FakeSnapshots()
    gate = HarnessToolGate(sandbox=sandbox, snapshots=snapshots)
    ctx.agent_tool_ids = {"other-tool"}

    with pytest.raises(ToolExecutionError) as exc:
        await gate.execute("harness.exec", {"cmd": "echo hi"}, ctx)

    assert exc.value.code == "permission_denied"
    assert snapshots.created == []
    assert sandbox.commands == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["../x", "/abs", "a/../../b", "C:/x", "a\\b"])
async def test_path_traversal_is_invalid_arguments(ctx, path) -> None:
    sandbox = FakeSandbox()
    snapshots = FakeSnapshots()
    gate = HarnessToolGate(sandbox=sandbox, snapshots=snapshots)

    with pytest.raises(ToolExecutionError) as exc:
        await gate.execute("harness.write_file", {"path": path, "content": "x"}, ctx)

    assert exc.value.code == "invalid_arguments"
    assert sandbox.commands == []
    assert snapshots.created == []


@pytest.mark.asyncio
async def test_read_file_does_not_checkpoint(ctx) -> None:
    sandbox = FakeSandbox(stdout="file-content")
    snapshots = FakeSnapshots()
    gate = HarnessToolGate(sandbox=sandbox, snapshots=snapshots)

    result = await gate.execute("harness.read_file", {"path": "docs/a.txt"}, ctx)

    assert result == {"content": "file-content"}
    assert snapshots.created == []
    assert snapshots.rollbacks == []
    assert sandbox.commands[0]["cmd"][0] == "sh"


@pytest.mark.asyncio
async def test_unknown_tool_is_tool_not_found(ctx) -> None:
    gate = HarnessToolGate(sandbox=FakeSandbox(), snapshots=FakeSnapshots())

    with pytest.raises(ToolExecutionError) as exc:
        await gate.execute("harness.unknown", {}, ctx)

    assert exc.value.code == "tool_not_found"


@pytest.mark.asyncio
async def test_retry_with_same_tool_call_id_reuses_checkpoint(ctx) -> None:
    sandbox = FakeSandbox(fail_times=1, stdout="recovered")
    snapshots = FakeSnapshots()
    gate = HarnessToolGate(sandbox=sandbox, snapshots=snapshots)

    with pytest.raises(ToolExecutionError) as first:
        await gate.execute("harness.exec", {"cmd": "echo hi"}, ctx)
    assert first.value.code == "exec_failed"

    result = await gate.execute("harness.exec", {"cmd": "echo hi"}, ctx)

    assert result["stdout"] == "recovered"
    assert snapshots.created == ["tool-1"]  # 只创建一次
    assert snapshots.rollbacks == ["tool-1"]  # 第一次失败回滚一次
    assert len(sandbox.commands) == 2


@pytest.mark.asyncio
async def test_gate_state_is_tenant_scoped() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    sandbox = BlockingSandbox(entered, release)
    snapshots = GatedSnapshots()
    gate = HarnessToolGate(sandbox=sandbox, snapshots=snapshots)
    tenant_a = uuid.UUID("11111111-1111-1111-1111-111111111111")
    tenant_b = uuid.UUID("22222222-2222-2222-2222-222222222222")
    ctx_a = ToolContext(
        tenant_id=tenant_a, tool_call_id="tool-1", workspace_id="demo-ws"
    )
    ctx_b = ToolContext(
        tenant_id=tenant_b, tool_call_id="tool-1", workspace_id="demo-ws"
    )

    task_a = asyncio.create_task(
        gate.execute("harness.exec", {"cmd": "echo hi"}, ctx_a)
    )
    task_b: asyncio.Task | None = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        task_b = asyncio.create_task(
            gate.execute("harness.exec", {"cmd": "echo hi"}, ctx_b)
        )
        # A 持有自己的 checkpoint 并阻塞；B 必须无需等待 A 就能创建自己的
        # checkpoint。若锁/缓存仍按 workspace 共享，这里会超时。
        await asyncio.wait_for(snapshots.second_checkpoint.wait(), timeout=2)
        assert snapshots.created == ["tool-1", "tool-1"]
        release.set()
        result_a, result_b = await asyncio.wait_for(
            asyncio.gather(task_a, task_b), timeout=2
        )
    finally:
        release.set()
        pending = [task for task in (task_a, task_b) if task is not None]
        for task in pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    assert result_a["stdout"] == "ok"
    assert result_b["stdout"] == "ok"
    assert snapshots.created == ["tool-1", "tool-1"]


@pytest.mark.asyncio
async def test_missing_tenant_is_denied_before_checkpoint(ctx, monkeypatch) -> None:
    sandbox = FakeSandbox()
    snapshots = FakeSnapshots()
    gate = HarnessToolGate(sandbox=sandbox, snapshots=snapshots)
    ctx.tenant_id = None
    monkeypatch.setattr(
        "app.harness.tools.current_tenant_id_or_none", lambda: None
    )

    with pytest.raises(ToolExecutionError) as exc:
        await gate.execute("harness.exec", {"cmd": "true"}, ctx)

    assert exc.value.code == "permission_denied"
    assert snapshots.created == []
    assert sandbox.commands == []


@pytest.mark.asyncio
async def test_write_tool_denied_for_read_scope_before_checkpoint(ctx) -> None:
    sandbox = FakeSandbox()
    snapshots = FakeSnapshots()
    gate = HarnessToolGate(sandbox=sandbox, snapshots=snapshots)
    ctx.permission_scope = "read"

    with pytest.raises(ToolExecutionError) as exc:
        await gate.execute("harness.write_file", {"path": "a.txt", "content": "x"}, ctx)

    assert exc.value.code == "permission_denied"
    assert snapshots.created == []
    assert sandbox.commands == []


@pytest.mark.asyncio
async def test_invalid_output_rolls_back_and_reports_invalid_output(ctx) -> None:
    sandbox = FakeSandbox()
    sandbox._stdout = 123  # 端口异常返回非字符串，output_schema 应拒绝
    snapshots = FakeSnapshots()
    gate = HarnessToolGate(sandbox=sandbox, snapshots=snapshots)

    with pytest.raises(ToolExecutionError) as exc:
        await gate.execute("harness.exec", {"cmd": "true"}, ctx)

    assert exc.value.code == "invalid_output"
    assert snapshots.rollbacks == ["tool-1"]


@pytest.mark.asyncio
async def test_exec_timeout_maps_to_exec_timeout(ctx) -> None:
    sandbox = FakeSandbox(timed_out=True)
    snapshots = FakeSnapshots()
    gate = HarnessToolGate(sandbox=sandbox, snapshots=snapshots)

    with pytest.raises(ToolExecutionError) as exc:
        await gate.execute("harness.exec", {"cmd": "sleep 9"}, ctx)

    assert exc.value.code == "exec_timeout"
    assert snapshots.rollbacks == ["tool-1"]


@pytest.mark.asyncio
async def test_rollback_tool_does_not_pre_checkpoint(ctx) -> None:
    sandbox = FakeSandbox()
    snapshots = FakeSnapshots()
    gate = HarnessToolGate(sandbox=sandbox, snapshots=snapshots)

    result = await gate.execute("harness.rollback", {"step_id": "step-8"}, ctx)

    assert result == {"step_id": "step-8", "rolled_back": True}
    assert snapshots.created == []
    assert snapshots.rollbacks == ["step-8"]
    assert sandbox.commands == []


@pytest.mark.asyncio
async def test_missing_workspace_is_denied(ctx) -> None:
    snapshots = FakeSnapshots()
    gate = HarnessToolGate(sandbox=FakeSandbox(), snapshots=snapshots)
    ctx.workspace_id = None

    with pytest.raises(ToolExecutionError) as exc:
        await gate.execute("harness.exec", {"cmd": "true"}, ctx)

    assert exc.value.code == "permission_denied"
    assert snapshots.created == []


def test_register_harness_tools_registers_five_specs(gate) -> None:
    registry = ToolRegistry(retry_base_delay=0)
    specs = register_harness_tools(registry, gate)

    assert [spec.tool_id for spec in specs] == [
        "harness.exec",
        "harness.write_file",
        "harness.read_file",
        "harness.checkpoint",
        "harness.rollback",
    ]
    assert all(spec.version == "1.0.0" for spec in specs)
    by_id = {spec.tool_id: spec for spec in specs}
    assert by_id["harness.exec"].permission_scope == "write"
    assert by_id["harness.exec"].side_effect is True
    assert by_id["harness.exec"].max_retries == 0
    assert by_id["harness.write_file"].permission_scope == "write"
    assert by_id["harness.write_file"].side_effect is True
    assert by_id["harness.read_file"].permission_scope == "read"
    assert by_id["harness.read_file"].side_effect is False
    assert by_id["harness.read_file"].max_retries == 1
    assert by_id["harness.checkpoint"].permission_scope == "write"
    assert by_id["harness.checkpoint"].side_effect is True
    assert by_id["harness.rollback"].permission_scope == "write"
    assert by_id["harness.rollback"].side_effect is True
    assert [spec.tool_id for spec in registry.list_tools()] == sorted(
        spec.tool_id for spec in specs
    )


@pytest.mark.asyncio
async def test_registry_delegates_to_gate(ctx) -> None:
    sandbox = FakeSandbox(stdout="through-registry")
    snapshots = FakeSnapshots()
    registry = ToolRegistry(retry_base_delay=0)
    register_harness_tools(registry, HarnessToolGate(sandbox=sandbox, snapshots=snapshots))

    result = await registry.execute("harness.exec", {"cmd": "echo hi"}, ctx)

    assert result.ok is True
    assert result.data["stdout"] == "through-registry"
    assert snapshots.created == ["tool-1"]


@pytest.mark.asyncio
async def test_checkpoint_id_falls_back_to_idempotency_key(ctx) -> None:
    sandbox = FakeSandbox()
    snapshots = FakeSnapshots()
    gate = HarnessToolGate(sandbox=sandbox, snapshots=snapshots)
    ctx.tool_call_id = None
    ctx.idempotency_key = "run-1:node-1"

    await gate.execute("harness.exec", {"cmd": "true"}, ctx)

    assert snapshots.created == ["run-1:node-1"]


def test_harness_audit_builder_omits_arguments_and_content(gate, ctx) -> None:
    registry = ToolRegistry(retry_base_delay=0)
    specs = {
        spec.tool_id: spec
        for spec in register_harness_tools(registry, gate)
    }
    spec = specs["harness.write_file"]
    detail = spec.audit_builder(
        spec,
        ctx,
        {"path": "a.txt", "content": "SECRET-CONTENT"},
        ToolResult(ok=True, data={"path": "a.txt"}, attempts=1),
    )
    assert detail["tool_id"] == "harness.write_file"
    assert detail["step_id"] == ctx.tool_call_id
    assert detail["workspace_id"] == ctx.workspace_id
    assert "arguments" not in detail
    assert "SECRET-CONTENT" not in repr(detail)
    assert "a.txt" not in repr(detail)
