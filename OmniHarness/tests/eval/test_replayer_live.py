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
from runtime.models import HarnessError, LLMResponse, ToolResult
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
    tmp_path: Path, *, second_files: dict[str, str] | None = None
) -> tuple[WorkspaceSnapshotter, Path, str, str]:
    """Create a real shadow repo with two commits."""
    workspace = tmp_path / "source"
    workspace.mkdir()
    (workspace / "state.txt").write_text("initial\n", encoding="utf-8")
    snapshotter = WorkspaceSnapshotter(
        workspace, metadata_root=tmp_path / "meta"
    )
    initial_commit = snapshotter.init()
    if second_files is None:
        (workspace / "state.txt").write_text(
            "checkpoint-2\n", encoding="utf-8"
        )
    else:
        for name, content in second_files.items():
            (workspace / name).write_text(content, encoding="utf-8")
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
    final_tree_hash: str | None = None,
    final_commit: str | None = None,
) -> Path:
    trace_root = tmp_path / "traces"
    shutil.copytree(_FIXTURE, trace_root / "trace-mini")
    manifest_path = trace_root / "trace-mini" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["initial_commit"] = initial_commit
    manifest["workspace_id"] = "live-workspace"
    manifest["final_commit"] = final_commit
    manifest["final_tree_hash"] = final_tree_hash
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return trace_root


class _LiveFileTools:
    """Real tool registry that writes into the worktree it is bound to."""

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


class _FalseTools:
    def __init__(self) -> None:
        self.executions: list[str] = []

    async def list_tools(self, agent_tools=None):
        return []

    async def execute(self, name: str, args: dict, ctx) -> ToolResult:
        self.executions.append(name)
        return ToolResult(
            ok=False, error_code="tool_failed", error={"message": "nope"}
        )


class _PartialAddSnapshotter:
    """Create a partial target before failing the real worktree add."""

    def __init__(self, inner: WorkspaceSnapshotter, target: Path) -> None:
        self.inner = inner
        self.target = target

    def __getattr__(self, name: str):
        return getattr(self.inner, name)

    def git(self, *args, **kwargs):
        if args[:2] == ("worktree", "add"):
            self.target.mkdir(parents=True, exist_ok=True)
            (self.target / "partial.txt").write_text(
                "partial", encoding="utf-8"
            )
            raise RuntimeError("injected worktree add failure")
        return self.inner.git(*args, **kwargs)


def _build_live_replayer(
    trace_root: Path,
    snapshotter: WorkspaceSnapshotter,
    store: SQLiteStateStore,
    worktree_root: Path | None,
    *,
    registry_factory=None,
    llm_factory=None,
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
        tool_registry=object(),
        sandbox_manager=object(),
        snapshotter_factory=snapshotter_factory,
        llm_factory=llm_factory or (lambda: ScriptedLLM([])),
        worktree_root=worktree_root,
        live_tool_registry_factory=registry_factory,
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
        tmp_path,
        initial_commit,
        final_tree_hash=expected_tree,
        final_commit=None,
    )
    worktree_root = tmp_path / "worktrees"
    holder: dict = {}

    def factory(target: Path):
        registry = _LiveFileTools(target)
        holder["registry"] = registry
        holder["target"] = target
        return registry

    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_live_replayer(
            trace_root,
            snapshotter,
            store,
            worktree_root,
            registry_factory=factory,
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

    registry = holder["registry"]
    assert registry.seen_state == "initial\n"
    assert not holder["target"].exists()
    assert snapshotter.current_head() == source_head
    assert (workspace / "state.txt").read_text(encoding="utf-8") == (
        source_content
    )


async def test_live_failure_cleans_up_temp_worktree(tmp_path: Path) -> None:
    snapshotter, workspace, initial_commit, source_head = _prepare_source(
        tmp_path
    )
    source_content = (workspace / "state.txt").read_text(encoding="utf-8")
    trace_root = _prepare_trace(
        tmp_path, initial_commit, final_tree_hash=None, final_commit=None
    )
    holder: dict = {}

    def factory(target: Path):
        holder["target"] = target
        return _RaisingTools()

    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_live_replayer(
            trace_root,
            snapshotter,
            store,
            None,
            registry_factory=factory,
        )
        result = await replayer.replay(
            "trace-mini", ReplayMode.SANDBOX_LIVE, llm_mode="recorded"
        )
    finally:
        store.close()

    assert result.status == "error"
    assert result.final_state == "FAILED"
    assert not holder["target"].exists()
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
        tmp_path,
        "deadbeef" * 5,
        final_tree_hash=None,
        final_commit=None,
    )
    worktree_root = tmp_path / "worktrees"
    target = worktree_root / "trace-mini"
    holder: dict = {}

    def factory(path: Path):
        holder["target"] = path
        return _LiveFileTools(path)

    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_live_replayer(
            trace_root,
            snapshotter,
            store,
            worktree_root,
            registry_factory=factory,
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


async def test_live_partial_worktree_add_failure_is_cleaned(
    tmp_path: Path,
) -> None:
    snapshotter, workspace, initial_commit, source_head = _prepare_source(
        tmp_path
    )
    source_content = (workspace / "state.txt").read_text(encoding="utf-8")
    trace_root = _prepare_trace(
        tmp_path, initial_commit, final_tree_hash=None, final_commit=None
    )
    worktree_root = tmp_path / "worktrees"
    target = worktree_root / "trace-mini"
    failing = _PartialAddSnapshotter(snapshotter, target)

    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_live_replayer(
            trace_root, failing, store, worktree_root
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

    # The cleaned target must not block the next replay.
    holder: dict = {}

    def factory(path: Path):
        holder["target"] = path
        return _LiveFileTools(path)

    second_store = SQLiteStateStore(tmp_path / "second.db")
    try:
        second = _build_live_replayer(
            trace_root,
            snapshotter,
            second_store,
            worktree_root,
            registry_factory=factory,
        )
        result = await second.replay(
            "trace-mini", ReplayMode.SANDBOX_LIVE, llm_mode="recorded"
        )
    finally:
        second_store.close()

    assert result.status == "ok", result.mismatches
    assert not holder["target"].exists()
    assert snapshotter.current_head() == source_head


async def test_live_resolves_final_commit_tree(tmp_path: Path) -> None:
    snapshotter, workspace, initial_commit, final_commit = _prepare_source(
        tmp_path, second_files={"notes.txt": "recorded"}
    )
    trace_root = _prepare_trace(
        tmp_path,
        initial_commit,
        final_tree_hash=None,
        final_commit=final_commit,
    )
    worktree_root = tmp_path / "worktrees"
    holder: dict = {}

    def factory(target: Path):
        registry = _LiveFileTools(target)
        holder["registry"] = registry
        return registry

    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_live_replayer(
            trace_root,
            snapshotter,
            store,
            worktree_root,
            registry_factory=factory,
        )
        result = await replayer.replay(
            "trace-mini", ReplayMode.SANDBOX_LIVE, llm_mode="recorded"
        )
    finally:
        store.close()

    assert result.status == "ok", result.mismatches
    assert result.mismatches == []
    assert result.final_workspace_commit != initial_commit
    assert snapshotter.current_head() == final_commit
    assert (workspace / "state.txt").read_text(encoding="utf-8") == (
        "initial\n"
    )


async def test_live_tool_errors_are_compared(tmp_path: Path) -> None:
    snapshotter, workspace, initial_commit, source_head = _prepare_source(
        tmp_path
    )
    source_content = (workspace / "state.txt").read_text(encoding="utf-8")
    trace_root = _prepare_trace(
        tmp_path, initial_commit, final_tree_hash=None, final_commit=None
    )
    worktree_root = tmp_path / "worktrees"
    holder: dict = {}

    def factory(target: Path):
        holder["target"] = target
        return _FalseTools()

    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_live_replayer(
            trace_root,
            snapshotter,
            store,
            worktree_root,
            registry_factory=factory,
        )
        result = await replayer.replay(
            "trace-mini", ReplayMode.SANDBOX_LIVE, llm_mode="recorded"
        )
    finally:
        store.close()

    assert result.status == "mismatch"
    assert result.tool_errors == 2
    fields = {mismatch["field"] for mismatch in result.mismatches}
    assert "tool_errors" in fields
    assert not holder["target"].exists()
    assert snapshotter.current_head() == source_head
    assert (workspace / "state.txt").read_text(encoding="utf-8") == (
        source_content
    )


async def test_live_llm_mode_uses_live_cost_and_skips_output_comparison(
    tmp_path: Path,
) -> None:
    snapshotter, _workspace, initial_commit, _source_head = _prepare_source(
        tmp_path
    )
    expected_tree = _expected_tree_hash(
        tmp_path, {"state.txt": "initial\n", "notes.txt": "recorded"}
    )
    trace_root = _prepare_trace(
        tmp_path,
        initial_commit,
        final_tree_hash=expected_tree,
        final_commit=None,
    )
    worktree_root = tmp_path / "worktrees"

    def llm_factory():
        return ScriptedLLM(
            [
                LLMResponse(
                    tool_calls=[
                        {
                            "id": "l1",
                            "name": "echo",
                            "arguments": {"text": "hello"},
                        }
                    ],
                    usage={"total_tokens": 7, "cost": 0.5},
                ),
                LLMResponse(
                    tool_calls=[
                        {
                            "id": "l2",
                            "name": "write",
                            "arguments": {
                                "path": "notes.txt",
                                "content": "recorded",
                            },
                        }
                    ],
                    usage={"total_tokens": 9, "cost": 0.25},
                ),
                LLMResponse(
                    content="live-done",
                    usage={"total_tokens": 11, "cost": 0.125},
                ),
            ]
        )

    def factory(target: Path):
        return _LiveFileTools(target)

    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_live_replayer(
            trace_root,
            snapshotter,
            store,
            worktree_root,
            registry_factory=factory,
            llm_factory=llm_factory,
        )
        result = await replayer.replay(
            "trace-mini", ReplayMode.SANDBOX_LIVE, llm_mode="live"
        )
    finally:
        store.close()

    assert result.status == "ok", result.mismatches
    assert result.total_tokens == 27
    assert result.total_cost == pytest.approx(0.875)
    assert result.final_state == "COMPLETED"


async def test_live_llm_cost_is_none_when_partial(tmp_path: Path) -> None:
    snapshotter, _workspace, initial_commit, _source_head = _prepare_source(
        tmp_path
    )
    expected_tree = _expected_tree_hash(
        tmp_path, {"state.txt": "initial\n", "notes.txt": "recorded"}
    )
    trace_root = _prepare_trace(
        tmp_path,
        initial_commit,
        final_tree_hash=expected_tree,
        final_commit=None,
    )
    worktree_root = tmp_path / "worktrees"

    def llm_factory():
        return ScriptedLLM(
            [
                LLMResponse(
                    tool_calls=[
                        {
                            "id": "l1",
                            "name": "echo",
                            "arguments": {"text": "hello"},
                        }
                    ],
                    usage={"total_tokens": 7, "cost": 0.5},
                ),
                LLMResponse(
                    tool_calls=[
                        {
                            "id": "l2",
                            "name": "write",
                            "arguments": {
                                "path": "notes.txt",
                                "content": "recorded",
                            },
                        }
                    ],
                    usage={"total_tokens": 9},
                ),
                LLMResponse(
                    content="live-done",
                    usage={"total_tokens": 11, "cost": 0.125},
                ),
            ]
        )

    def factory(target: Path):
        return _LiveFileTools(target)

    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_live_replayer(
            trace_root,
            snapshotter,
            store,
            worktree_root,
            registry_factory=factory,
            llm_factory=llm_factory,
        )
        result = await replayer.replay(
            "trace-mini", ReplayMode.SANDBOX_LIVE, llm_mode="live"
        )
    finally:
        store.close()

    assert result.status == "ok", result.mismatches
    assert result.total_cost is None


async def test_live_refuses_to_delete_unregistered_target(
    tmp_path: Path,
) -> None:
    snapshotter, workspace, initial_commit, source_head = _prepare_source(
        tmp_path
    )
    source_content = (workspace / "state.txt").read_text(encoding="utf-8")
    trace_root = _prepare_trace(
        tmp_path, initial_commit, final_tree_hash=None, final_commit=None
    )
    worktree_root = tmp_path / "worktrees"
    target = worktree_root / "trace-mini"
    target.mkdir(parents=True)
    sentinel = target / "keep.txt"
    sentinel.write_text("do-not-delete", encoding="utf-8")

    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_live_replayer(
            trace_root, snapshotter, store, worktree_root
        )
        with pytest.raises(HarnessError) as excinfo:
            await replayer.replay(
                "trace-mini", ReplayMode.SANDBOX_LIVE, llm_mode="recorded"
            )
    finally:
        store.close()

    assert excinfo.value.code == "replay_worktree_target_exists"
    assert sentinel.read_text(encoding="utf-8") == "do-not-delete"
    assert snapshotter.current_head() == source_head
    assert (workspace / "state.txt").read_text(encoding="utf-8") == (
        source_content
    )


@pytest.mark.parametrize(
    "bad_id",
    ["../victim", "../../victim", "a/b", "..", ".", "__ABS__"],
)
async def test_live_rejects_unsafe_trace_id(
    tmp_path: Path, bad_id: str
) -> None:
    snapshotter, workspace, initial_commit, source_head = _prepare_source(
        tmp_path
    )
    source_content = (workspace / "state.txt").read_text(encoding="utf-8")
    victim = tmp_path / "victim"
    victim.mkdir()
    sentinel = victim / "keep.txt"
    sentinel.write_text("victim", encoding="utf-8")
    trace_root = tmp_path / "traces"
    worktree_root = tmp_path / "worktrees"
    trace_id = str((tmp_path / "absolute").resolve()) if bad_id == "__ABS__" else bad_id

    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_live_replayer(
            trace_root, snapshotter, store, worktree_root
        )
        with pytest.raises(HarnessError) as excinfo:
            await replayer.replay(
                trace_id, ReplayMode.SANDBOX_LIVE, llm_mode="recorded"
            )
    finally:
        store.close()

    assert excinfo.value.code == "replay_trace_invalid"
    assert sentinel.read_text(encoding="utf-8") == "victim"
    assert not worktree_root.exists()
    assert snapshotter.current_head() == source_head
    assert (workspace / "state.txt").read_text(encoding="utf-8") == (
        source_content
    )


async def test_live_rejects_target_inside_source_workspace(
    tmp_path: Path,
) -> None:
    snapshotter, workspace, initial_commit, source_head = _prepare_source(
        tmp_path
    )
    source_content = (workspace / "state.txt").read_text(encoding="utf-8")
    trace_root = _prepare_trace(
        tmp_path, initial_commit, final_tree_hash=None, final_commit=None
    )

    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_live_replayer(
            trace_root, snapshotter, store, workspace
        )
        with pytest.raises(HarnessError) as excinfo:
            await replayer.replay(
                "trace-mini", ReplayMode.SANDBOX_LIVE, llm_mode="recorded"
            )
    finally:
        store.close()

    assert excinfo.value.code == "replay_worktree_failed"
    assert not (workspace / "trace-mini").exists()
    assert snapshotter.current_head() == source_head
    assert (workspace / "state.txt").read_text(encoding="utf-8") == (
        source_content
    )


async def test_live_rejects_corrupt_trace(tmp_path: Path) -> None:
    snapshotter, workspace, initial_commit, source_head = _prepare_source(
        tmp_path
    )
    source_content = (workspace / "state.txt").read_text(encoding="utf-8")
    trace_root = _prepare_trace(
        tmp_path, initial_commit, final_tree_hash=None, final_commit=None
    )
    spans_path = trace_root / "trace-mini" / "spans.jsonl"
    lines = []
    for line in spans_path.read_text(encoding="utf-8").splitlines():
        span = json.loads(line)
        if span["type"] == "TOOL_EXEC" and span["status"] == "ok":
            span["attributes"].pop("tool_call_seq", None)
        lines.append(json.dumps(span))
    spans_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    worktree_root = tmp_path / "worktrees"
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_live_replayer(
            trace_root, snapshotter, store, worktree_root
        )
        with pytest.raises(HarnessError) as excinfo:
            await replayer.replay(
                "trace-mini", ReplayMode.SANDBOX_LIVE, llm_mode="recorded"
            )
    finally:
        store.close()

    assert excinfo.value.code == "replay_span_invalid"
    assert not worktree_root.exists()
    assert snapshotter.current_head() == source_head
    assert (workspace / "state.txt").read_text(encoding="utf-8") == (
        source_content
    )
