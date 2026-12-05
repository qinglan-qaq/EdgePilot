"""SANDBOX_LIVE replay on an isolated real Git worktree (P4 Task 4).

These tests use the real ``WorkspaceSnapshotter`` shadow repository, real Git
worktrees and the real runtime.  Only the LLM and the tool registry are
boundary fakes.  No Docker marker is involved: live replay isolation is a
Git/filesystem concern.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from eval.replayer import ReplayMode, TrajectoryReplayer
from runtime.engine import HarnessRuntime
from runtime.models import HarnessError, ToolResult
from runtime.state_store import SQLiteStateStore
from tests.runtime.support import ScriptedLLM
from workspace.snapshot import WorkspaceSnapshotter

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "trace-mini"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _expected_tree_hash(root: Path, files: dict[str, str]) -> str:
    """Compute Git's tree hash independently of the replayer implementation."""
    repo = root / "expected-tree"
    repo.mkdir()
    for name, content in files.items():
        (repo / name).write_text(content, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@local")
    _git(repo, "config", "user.name", "Test")
    # The shadow snapshotter disables global Git config; match its byte-exact
    # blob storage so the tree hash is comparable.
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "expected")
    return _git(repo, "rev-parse", "HEAD^{tree}")


def _prepare_source(
    tmp_path: Path,
) -> tuple[WorkspaceSnapshotter, Path, str, str]:
    """Create a real shadow repo with two commits and a dirty-ish source."""
    workspace = tmp_path / "source"
    workspace.mkdir()
    (workspace / "state.txt").write_text("initial\n", encoding="utf-8")
    snapshotter = WorkspaceSnapshotter(
        workspace, metadata_root=tmp_path / "meta"
    )
    initial_commit = snapshotter.init()
    (workspace / "state.txt").write_text(
        "checkpoint-2\n", encoding="utf-8"
    )
    second = snapshotter.create_checkpoint("cp2")
    assert second.commit_hash != initial_commit
    return (
        snapshotter,
        workspace,
        initial_commit,
        second.commit_hash,
    )


def _prepare_trace(
    tmp_path: Path,
    initial_commit: str,
    *,
    final_tree_hash: str | None,
) -> Path:
    trace_root = tmp_path / "traces"
    shutil.copytree(_FIXTURE, trace_root / "trace-mini")
    manifest_path = trace_root / "trace-mini" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["initial_commit"] = initial_commit
    manifest["workspace_id"] = "live-workspace"
    if final_tree_hash is not None:
        manifest["final_tree_hash"] = final_tree_hash
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return trace_root


class _LiveFileTools:
    """Real tool registry bound to the deterministic worktree path."""

    def __init__(self, target: Path) -> None:
        self.target = target
        self.executions: list[str] = []
        self.seen_state: str | None = None

    async def list_tools(self, agent_tools=None):
        return []

    async def execute(self, name: str, args: dict, ctx) -> ToolResult:
        self.executions.append(name)
        if name == "echo":
            return ToolResult(ok=True, data={"echo": args.get("text")})
        if name == "write":
            self.seen_state = (self.target / "state.txt").read_text(
                encoding="utf-8"
            )
            path = self.target / args["path"]
            path.write_text(args["content"], encoding="utf-8")
            return ToolResult(ok=True, data={"path": args["path"]})
        raise HarnessError("unknown_tool", f"unknown tool {name}")


class _RaisingTools:
    def __init__(self) -> None:
        self.executions: list[str] = []

    async def list_tools(self, agent_tools=None):
        return []

    async def execute(self, name: str, args: dict, ctx) -> ToolResult:
        self.executions.append(name)
        raise HarnessError("tool_boom", "live tool failed")


def _build_live_replayer(
    trace_root: Path,
    snapshotter: WorkspaceSnapshotter,
    registry,
    store: SQLiteStateStore,
    worktree_root: Path,
) -> TrajectoryReplayer:
    def runtime_factory(*, tools, llm, workspace=None):
        return HarnessRuntime(
            store=store,
            llm=llm,
            tools=tools,
            workspace=workspace,
            sandbox=object(),
        )

    def snapshotter_factory(workspace_id: str) -> WorkspaceSnapshotter:
        return snapshotter

    return TrajectoryReplayer(
        trace_root=trace_root,
        runtime_factory=runtime_factory,
        tool_registry=registry,
        sandbox_manager=object(),
        snapshotter_factory=snapshotter_factory,
        llm_factory=lambda: ScriptedLLM([]),
        worktree_root=worktree_root,
    )


async def test_live_replay_restores_initial_commit(tmp_path: Path) -> None:
    snapshotter, workspace, initial_commit, source_head = _prepare_source(
        tmp_path
    )
    source_content = (workspace / "state.txt").read_text(encoding="utf-8")
    expected_tree = _expected_tree_hash(
        tmp_path, {"state.txt": "initial\n", "notes.txt": "recorded"}
    )
    trace_root = _prepare_trace(
        tmp_path, initial_commit, final_tree_hash=expected_tree
    )
    worktree_root = tmp_path / "worktrees"
    target = worktree_root / "trace-mini"
    registry = _LiveFileTools(target)
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_live_replayer(
            trace_root, snapshotter, registry, store, worktree_root
        )
        result = await replayer.replay(
            "trace-mini", ReplayMode.SANDBOX_LIVE, llm_mode="recorded"
        )
    finally:
        store.close()

    assert result.status == "ok", result.mismatches
    assert result.mismatches == []
    assert result.mode is ReplayMode.SANDBOX_LIVE
    assert result.final_state == "COMPLETED"
    assert result.final_workspace_commit is not None
    assert result.final_workspace_commit != initial_commit
    assert result.tool_calls == 2
    assert result.tool_errors == 0

    assert registry.executions == ["echo", "write"]
    assert registry.seen_state == "initial\n"
    assert not target.exists()
    assert snapshotter.current_head() == source_head
    assert (workspace / "state.txt").read_text(encoding="utf-8") == (
        source_content
    )


async def test_live_failure_cleans_up_worktree(tmp_path: Path) -> None:
    snapshotter, workspace, initial_commit, source_head = _prepare_source(
        tmp_path
    )
    source_content = (workspace / "state.txt").read_text(encoding="utf-8")
    trace_root = _prepare_trace(
        tmp_path, initial_commit, final_tree_hash=None
    )
    worktree_root = tmp_path / "worktrees"
    target = worktree_root / "trace-mini"
    registry = _RaisingTools()
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_live_replayer(
            trace_root, snapshotter, registry, store, worktree_root
        )
        result = await replayer.replay(
            "trace-mini", ReplayMode.SANDBOX_LIVE, llm_mode="recorded"
        )
    finally:
        store.close()

    assert result.status == "error"
    assert result.final_state == "FAILED"
    assert not target.exists()
    assert snapshotter.current_head() == source_head
    assert (workspace / "state.txt").read_text(encoding="utf-8") == (
        source_content
    )


async def test_live_rejects_missing_initial_commit(tmp_path: Path) -> None:
    snapshotter, workspace, _initial_commit, source_head = _prepare_source(
        tmp_path
    )
    source_content = (workspace / "state.txt").read_text(encoding="utf-8")
    trace_root = _prepare_trace(
        tmp_path, "deadbeef" * 5, final_tree_hash=None
    )
    worktree_root = tmp_path / "worktrees"
    target = worktree_root / "trace-mini"
    registry = _LiveFileTools(target)
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_live_replayer(
            trace_root, snapshotter, registry, store, worktree_root
        )
        with pytest.raises(HarnessError) as excinfo:
            await replayer.replay(
                "trace-mini", ReplayMode.SANDBOX_LIVE, llm_mode="recorded"
            )
    finally:
        store.close()

    assert excinfo.value.code == "replay_worktree_failed"
    assert not target.exists()
    assert snapshotter.current_head() == source_head
    assert (workspace / "state.txt").read_text(encoding="utf-8") == (
        source_content
    )
