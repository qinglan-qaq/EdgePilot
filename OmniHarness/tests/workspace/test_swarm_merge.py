import subprocess
from pathlib import Path

import pytest

from tests.support.fake_docker import ExecResponse, FakeDocker
from workspace.models import HarnessError, SandboxSpec
from workspace.sandbox import SandboxManager
from workspace.snapshot import WorkspaceSnapshotter
from workspace.swarm_merge import SwarmWorkspaceCoordinator


def _sandbox_manager(
    workspaces_root: Path, *, exit_code: int = 0, stdout: bytes = b"", stderr: bytes = b""
) -> tuple[SandboxManager, FakeDocker]:
    def handler(cmd, env, workdir):
        return ExecResponse(exit_code=exit_code, stdout=stdout, stderr=stderr if exit_code else b"")

    docker = FakeDocker(exec_handler=handler)
    docker.volumes.create("workspace_data")
    manager = SandboxManager(
        docker,
        workspaces_root=workspaces_root,
        mounted_volumes={"workspace_data"},
        retry_sleep=lambda _seconds: None,
    )
    return manager, docker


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


def test_verify_cmd_runs_in_fresh_sandbox_with_ci_env(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "app.py").write_text("v1\n")
    snapshotter.create_checkpoint("base")
    manager, docker = _sandbox_manager(tmp_path.parent, exit_code=0, stdout=b"ok")
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
        sandbox_manager=manager,
    )
    created = coordinator.create_agent_workspace("a")
    (Path(created.worktree_path) / "app.py").write_text("v2\n")

    result = coordinator.merge_agent_branch("a", verify_cmd="pytest -q")

    assert result.status == "merged"
    assert (tmp_path / "app.py").read_text() == "v2\n"
    verify_calls = [item for item in docker.exec_creates if "pytest -q" in item["cmd"]]
    assert verify_calls
    assert all(item["environment"]["CI"] == "true" for item in verify_calls)
    assert all(item["environment"]["HARNESS_VERIFY"] == "1" for item in verify_calls)
    container_env = docker.containers.last_create_kwargs["environment"]
    assert container_env["CI"] == "true"
    assert container_env["HARNESS_VERIFY"] == "1"


def test_verification_failure_rolls_back(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "app.py").write_text("v1\n")
    base = snapshotter.create_checkpoint("base")
    manager, _docker = _sandbox_manager(tmp_path.parent, exit_code=1, stderr=b"boom")
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
        sandbox_manager=manager,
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


def test_repeated_merge_replays_stored_result_after_restart(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path, metadata_root=tmp_path.parent / "mini-meta")
    snapshotter.init()
    (tmp_path / "app.py").write_text("v1\n")
    snapshotter.create_checkpoint("base")
    first_coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )
    created = first_coordinator.create_agent_workspace("a")
    (Path(created.worktree_path) / "app.py").write_text("v2\n")
    first = first_coordinator.merge_agent_branch("a")

    restarted = WorkspaceSnapshotter(tmp_path, metadata_root=tmp_path.parent / "mini-meta")
    second_coordinator = SwarmWorkspaceCoordinator(
        restarted,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )
    second = second_coordinator.merge_agent_branch("a")

    assert first.status == "merged"
    assert second.model_dump(mode="json") == first.model_dump(mode="json")


def test_conflict_blocks_are_capped_per_file(tmp_path: Path) -> None:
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
    assert all(len(block) <= 16 * 1024 for block in second.conflict_blocks.values())
    assert all(block for block in second.conflict_blocks.values())


def test_non_conflict_merge_failure_resets_target(tmp_path: Path) -> None:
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
    (Path(created.worktree_path) / "new.txt").write_text("agent\n")
    (tmp_path / "new.txt").write_text("untracked\n")

    result = coordinator.merge_agent_branch("a")

    assert result.status == "error"
    assert result.rolled_back is True
    assert snapshotter.current_head() == base.commit_hash
    assert (tmp_path / "new.txt").read_text() == "untracked\n"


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


def test_verification_spec_is_injectable(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "app.py").write_text("v1\n")
    snapshotter.create_checkpoint("base")
    manager, docker = _sandbox_manager(tmp_path.parent)
    spec = SandboxSpec(workspace_id=tmp_path.name, workspaces_root=str(tmp_path.parent))
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
        sandbox_manager=manager,
        sandbox_spec=spec,
    )
    created = coordinator.create_agent_workspace("a")
    (Path(created.worktree_path) / "app.py").write_text("v2\n")

    assert coordinator.merge_agent_branch("a", verify_cmd="pytest -q").status == "merged"
    assert docker.containers.last_create_kwargs["environment"]["HARNESS_VERIFY"] == "1"


def test_fixture_workspace_mini_merges_two_agents(tmp_path: Path) -> None:
    import shutil

    from tests.fixtures import __name__ as _  # noqa: F401

    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "workspace-mini"
    workspace = tmp_path / "mini"
    workspace.mkdir()
    shutil.copytree(fixture / "step1", workspace, dirs_exist_ok=True)
    snapshotter = WorkspaceSnapshotter(workspace)
    snapshotter.init()
    snapshotter.create_checkpoint("base")
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter, workspace, workspaces_root=tmp_path
    )
    a = coordinator.create_agent_workspace("a")
    b = coordinator.create_agent_workspace("b")
    (Path(a.worktree_path) / "README.md").write_text("# agent a\n")
    (Path(b.worktree_path) / "app.py").write_text((fixture / "step2" / "app.py").read_text())
    (Path(b.worktree_path) / "src" / "util.py").write_text(
        (fixture / "step2" / "src" / "util.py").read_text()
    )

    first = coordinator.merge_agent_branch("a")
    second = coordinator.merge_agent_branch("b")

    assert first.status == "merged"
    assert second.status == "merged"
    assert (workspace / "README.md").read_text() == "# agent a\n"
    assert (workspace / "src" / "util.py").read_text().endswith(
        "def double(value):\n    return value * 2\n"
    )
    assert (workspace / "app.py").read_text().startswith('def greet(name):\n    return f"hello, ')
