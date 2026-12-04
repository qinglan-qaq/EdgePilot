import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import pytest

from workspace.models import ExecResult, HarnessError, SandboxInfo, SandboxSpec
from workspace.snapshot import WorkspaceSnapshotter
from workspace.swarm_merge import SwarmWorkspaceCoordinator


class FakeSandbox:
    """Boundary double for SandboxManager; never touches Docker."""

    def __init__(self, code: int, *, on_exec: Callable[[str], None] | None = None) -> None:
        self.code = code
        self.on_exec = on_exec
        self.commands: list[str] = []
        self.timeouts: list[float] = []
        self.cwds: list[str | None] = []
        self.stopped: list[str] = []
        self._infos: dict[str, SandboxInfo] = {}
        self._created = 0

    async def create(self, spec: SandboxSpec) -> SandboxInfo:
        self._created += 1
        now = datetime.now(timezone.utc)
        info = SandboxInfo(
            sandbox_id=f"fake-{self._created}",
            container_id=f"fake-container-{self._created}",
            workspace_id=spec.workspace_id,
            volume_name=spec.volume_name,
            workdir=spec.workdir,
            status="created",
            created_at=now,
            last_used_at=now,
        )
        self._infos[info.sandbox_id] = info
        return info

    async def start(self, sandbox_id: str) -> SandboxInfo:
        info = self._infos[sandbox_id].model_copy(update={"status": "running"})
        self._infos[sandbox_id] = info
        return info

    async def stop(self, sandbox_id: str, **kwargs: object) -> None:
        self.stopped.append(sandbox_id)
        self._infos.pop(sandbox_id, None)

    async def exec_command(
        self,
        sandbox_id: str,
        cmd: str,
        timeout_sec: float,
        *,
        cwd: str | None = None,
        **kwargs: object,
    ) -> ExecResult:
        assert sandbox_id in self._infos
        self.commands.append(cmd)
        self.timeouts.append(timeout_sec)
        self.cwds.append(cwd)
        if self.on_exec is not None:
            self.on_exec(cmd)
        ok = self.code == 0
        return ExecResult(
            exit_code=self.code,
            stdout="ok" if ok else "",
            stderr="" if ok else "boom",
            duration_ms=1,
            timed_out=False,
        )


def test_two_agents_same_file_conflict(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "app.py").write_text("value = 1\n")
    base = snapshotter.create_checkpoint("base")
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )
    a = coordinator.create_agent_workspace("a")
    b = coordinator.create_agent_workspace("b")
    (Path(a.worktree_path) / "app.py").write_text("value = 2\n")
    (Path(b.worktree_path) / "app.py").write_text("value = 3\n")

    first = coordinator.merge_agent_branch("a")
    second = coordinator.merge_agent_branch("b")

    assert first.status == "merged"
    assert first.merge_commit is not None
    assert second.status == "conflict"
    assert second.rolled_back is True
    assert "app.py" in second.conflict_files
    assert "<<<<<<<" in second.conflict_blocks["app.py"]
    assert snapshotter.current_head() == first.merge_commit
    assert (tmp_path / "app.py").read_text() == "value = 2\n"
    assert a.base_hash == base.commit_hash
    assert b.base_hash == base.commit_hash


def test_merge_without_agent_changes_is_noop(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    base = snapshotter.init()
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )
    coordinator.create_agent_workspace("idle")

    result = coordinator.merge_agent_branch("idle")

    assert result.status == "noop"
    assert result.pre_merge_hash == base
    assert snapshotter.current_head() == base


def test_create_list_and_cleanup_agent_workspaces(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )

    created = coordinator.create_agent_workspace("alpha")
    listed = coordinator.list_agent_workspaces()

    assert created.branch == "agent/alpha"
    assert Path(created.worktree_path).is_dir()
    assert [workspace.agent_id for workspace in listed] == ["alpha"]
    assert listed[0].branch == "agent/alpha"

    head_before = snapshotter.current_head()
    status_before = snapshotter.git("status", "--porcelain").stdout

    coordinator.cleanup_agent_workspace("alpha")
    coordinator.cleanup_agent_workspace("alpha")

    assert not Path(created.worktree_path).exists()
    assert coordinator.list_agent_workspaces() == []
    assert snapshotter.current_head() == head_before
    assert snapshotter.git("status", "--porcelain").stdout == status_before


def test_verify_cmd_runs_in_fresh_sandbox(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "app.py").write_text("v1\n")
    snapshotter.create_checkpoint("base")
    marker = tmp_path / "verify-marker"
    sandbox = FakeSandbox(0, on_exec=lambda _cmd: marker.write_text("ran"))
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
        sandbox_manager=sandbox,
    )
    created = coordinator.create_agent_workspace("a")
    (Path(created.worktree_path) / "app.py").write_text("v2\n")

    result = coordinator.merge_agent_branch("a", verify_cmd="pytest -q")

    assert result.status == "merged"
    assert marker.exists()
    assert sandbox.commands == ["pytest -q"]
    assert sandbox.timeouts == [120.0]
    assert sandbox.cwds == [str(tmp_path)]
    assert sandbox.stopped == ["fake-1"]


def test_verification_failure_rolls_back(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "app.py").write_text("v1\n")
    base = snapshotter.create_checkpoint("base")
    sandbox = FakeSandbox(1)
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
        sandbox_manager=sandbox,
    )
    created = coordinator.create_agent_workspace("a")
    (Path(created.worktree_path) / "app.py").write_text("v2\n")

    result = coordinator.merge_agent_branch("a", verify_cmd="pytest -q", verify_timeout_sec=30)

    assert result.status == "verification_failed"
    assert result.rolled_back is True
    assert result.merge_commit is None
    assert result.verify_exit_code == 1
    assert result.verify_stderr == "boom"
    assert snapshotter.current_head() == base.commit_hash
    assert (tmp_path / "app.py").read_text() == "v1\n"
    assert sandbox.commands == ["pytest -q"]
    assert sandbox.timeouts == [30.0]
    branch_probe = snapshotter.git(
        "show-ref", "--verify", "--quiet", "refs/heads/agent/a", check=False
    )
    assert branch_probe.returncode == 0


def test_verify_cmd_without_sandbox_manager_is_rejected(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "app.py").write_text("v1\n")
    base = snapshotter.create_checkpoint("base")
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )
    created = coordinator.create_agent_workspace("a")
    (Path(created.worktree_path) / "app.py").write_text("v2\n")

    result = coordinator.merge_agent_branch("a", verify_cmd="pytest -q")

    assert result.status == "error"
    assert result.message == "sandbox_required"
    assert result.merge_commit is None
    assert snapshotter.current_head() == base.commit_hash
    assert (tmp_path / "app.py").read_text() == "v1\n"


def test_worktree_with_foreign_gitdir_is_rejected(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    host = tmp_path.parent / f"{tmp_path.name}-host.git"
    subprocess.run(["git", "init", "--bare", str(host)], check=True, capture_output=True)
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )
    created = coordinator.create_agent_workspace("evil")
    gitfile = Path(created.worktree_path, ".git")
    gitfile.unlink()
    gitfile.write_text(f"gitdir: {host.as_posix()}\n")

    with pytest.raises(HarnessError) as exc_info:
        coordinator.merge_agent_branch("evil")

    assert exc_info.value.code == "path_escape"


def test_workspace_dir_outside_workspaces_root_is_rejected(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()

    with pytest.raises(HarnessError) as exc_info:
        SwarmWorkspaceCoordinator(
            snapshotter,
            tmp_path,
            workspaces_root=tmp_path.parent / "elsewhere",
        )

    assert exc_info.value.code == "path_escape"


def test_conflict_blocks_total_is_capped(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    for name in ("big1.txt", "big2.txt"):
        (tmp_path / name).write_text("base\n" * 2000)
    snapshotter.create_checkpoint("base")
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )
    a = coordinator.create_agent_workspace("a")
    b = coordinator.create_agent_workspace("b")
    for created, line in ((a, "a\n"), (b, "b\n")):
        for name in ("big1.txt", "big2.txt"):
            (Path(created.worktree_path) / name).write_text(line * 2000)

    assert coordinator.merge_agent_branch("a").status == "merged"
    second = coordinator.merge_agent_branch("b")

    assert second.status == "conflict"
    assert set(second.conflict_blocks) == {"big1.txt", "big2.txt"}
    assert sum(len(block) for block in second.conflict_blocks.values()) <= 16 * 1024


def test_invalid_agent_id_is_rejected(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )

    with pytest.raises(HarnessError) as exc_info:
        coordinator.create_agent_workspace("../../escape")

    assert exc_info.value.code == "invalid_agent_id"
    assert not coordinator.worktrees_root.exists()
