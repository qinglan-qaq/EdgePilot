"""Sandbox tool registry contract (Task 3)."""

from __future__ import annotations

import pytest

from harness_control.tools import SandboxToolRegistry
from runtime.models import ToolContext
from workspace.models import ExecResult


class FakeSandbox:
    def __init__(
        self,
        *,
        fail: bool = False,
        exit_code: int = 0,
        stdout: str = "ok",
    ) -> None:
        self.fail = fail
        self.exit_code = exit_code
        self.stdout = stdout
        self.calls: list[tuple] = []

    async def exec_command(
        self, cmd, timeout_sec, cwd=None, env=None
    ) -> ExecResult:
        self.calls.append((cmd, timeout_sec, cwd, env))
        if self.fail:
            raise RuntimeError("docker unavailable")
        return ExecResult(
            exit_code=self.exit_code,
            stdout=self.stdout,
            stderr="",
            duration_ms=1,
            timed_out=False,
        )


class FakeWorkspace:
    def __init__(self) -> None:
        self.checkpoints: list[str] = []
        self.rollbacks: list[str] = []

    async def create_checkpoint(self, step_id: str) -> dict:
        self.checkpoints.append(step_id)
        return {"step_id": step_id, "commit_hash": "abc", "noop": False}

    async def rollback_to_step(self, step_id: str) -> dict:
        self.rollbacks.append(step_id)
        return {"rolled_back": True, "commit_hash": "def"}


@pytest.fixture
def ctx() -> ToolContext:
    return ToolContext(
        run_id="run-1",
        step_id="step-7",
        workspace_id="demo-ws",
        trace_id="trace-1",
    )


def make_registry(
    *, sandbox: FakeSandbox | None = None, workspace: FakeWorkspace | None = None
) -> tuple[SandboxToolRegistry, FakeSandbox, FakeWorkspace]:
    sandbox = sandbox or FakeSandbox()
    workspace = workspace or FakeWorkspace()
    registry = SandboxToolRegistry(
        workspace, sandbox, workspace_id="demo-ws"
    )
    return registry, sandbox, workspace


@pytest.mark.asyncio
async def test_tool_list_has_all_harness_tools() -> None:
    registry, _, _ = make_registry()

    tools = await registry.list_tools()

    by_name = {tool.name: tool for tool in tools}
    assert set(by_name) == {
        "harness.exec",
        "harness.write_file",
        "harness.read_file",
        "harness.checkpoint",
        "harness.rollback",
    }
    assert by_name["harness.exec"].side_effect is True
    assert by_name["harness.write_file"].side_effect is True
    assert by_name["harness.rollback"].side_effect is True
    assert by_name["harness.read_file"].side_effect is False


@pytest.mark.asyncio
async def test_exec_forwards_cmd_and_timeout(ctx: ToolContext) -> None:
    registry, sandbox, _ = make_registry()

    result = await registry.execute(
        "harness.exec", {"cmd": "echo hi", "timeout_sec": 2.5}, ctx
    )

    assert result.ok is True
    assert sandbox.calls == [("echo hi", 2.5, None, None)]


@pytest.mark.asyncio
async def test_checkpoint_uses_context_step_id(ctx: ToolContext) -> None:
    registry, _, workspace = make_registry()

    result = await registry.execute("harness.checkpoint", {}, ctx)

    assert result.ok is True
    assert workspace.checkpoints == ["step-7"]
    assert result.data["commit_hash"] == "abc"


@pytest.mark.asyncio
async def test_checkpoint_tool_rollback_forwards_step(ctx: ToolContext) -> None:
    registry, _, workspace = make_registry()

    result = await registry.execute(
        "harness.rollback", {"step_id": "step-2"}, ctx
    )

    assert result.ok is True
    assert workspace.rollbacks == ["step-2"]
    assert result.data == {"rolled_back": True, "commit_hash": "def"}


@pytest.mark.asyncio
async def test_unknown_tool_fails_closed(ctx: ToolContext) -> None:
    registry, sandbox, workspace = make_registry()

    result = await registry.execute("harness.nope", {}, ctx)

    assert result.ok is False
    assert result.error_code == "tool_not_found"
    assert sandbox.calls == []
    assert workspace.checkpoints == []


@pytest.mark.asyncio
async def test_sandbox_error_becomes_execution_failed(
    ctx: ToolContext,
) -> None:
    registry, _, _ = make_registry(sandbox=FakeSandbox(fail=True))

    result = await registry.execute("harness.exec", {"cmd": "false"}, ctx)

    assert result.ok is False
    assert result.error_code == "execution_failed"
    assert result.error["type"] == "RuntimeError"
    assert "docker unavailable" in result.error["message"]


@pytest.mark.asyncio
async def test_write_file_rejects_parent_traversal(
    ctx: ToolContext,
) -> None:
    registry, sandbox, _ = make_registry()

    result = await registry.execute(
        "harness.write_file",
        {"path": "../escape.txt", "content": "nope"},
        ctx,
    )

    assert result.ok is False
    assert result.error_code == "execution_failed"
    assert sandbox.calls == []


@pytest.mark.asyncio
async def test_nonzero_exec_is_not_ok(ctx: ToolContext) -> None:
    registry, _, _ = make_registry(
        sandbox=FakeSandbox(exit_code=1, stdout="")
    )

    result = await registry.execute(
        "harness.exec", {"cmd": "false"}, ctx
    )

    assert result.ok is False
    assert result.error_code == "exec_failed"
    assert result.data["exit_code"] == 1
