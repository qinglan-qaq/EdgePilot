"""Deterministic mock replay through the public replayer seam (P4 Task 3).

The trace fixture is copied out of the repository so a real temporary Git
commit/workspace id can replace the fixed values; the committed fixture itself
never contains a machine-specific hash.  All tool execution goes through a
boundary fake registry whose execution list proves no real side effect ran.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from eval.replayer import ReplayMode, ReplayResult, TrajectoryReplayer
from runtime.engine import HarnessRuntime
from runtime.models import HarnessError
from runtime.state_store import SQLiteStateStore
from tests.runtime.support import FakeTools, ScriptedLLM
from workspace.snapshot import WorkspaceSnapshotter

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "trace-mini"


def _copy_fixture(
    tmp_path: Path, *, drop_tool_call_seq: int | None = None
) -> tuple[Path, WorkspaceSnapshotter, Path]:
    """Copy the fixed trace and point it at a real temporary Git commit."""
    trace_root = tmp_path / "traces"
    shutil.copytree(_FIXTURE, trace_root / "trace-mini")

    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    (workspace_dir / "state.txt").write_text("initial\n", encoding="utf-8")
    snapshotter = WorkspaceSnapshotter(
        workspace_dir, metadata_root=tmp_path / "meta"
    )
    initial_commit = snapshotter.init()

    manifest_path = trace_root / "trace-mini" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["initial_commit"] = initial_commit
    manifest["workspace_id"] = "replay-workspace"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    if drop_tool_call_seq is not None:
        spans_path = trace_root / "trace-mini" / "spans.jsonl"
        kept = []
        for line in spans_path.read_text(encoding="utf-8").splitlines():
            span = json.loads(line)
            if (
                span["type"] == "TOOL_EXEC"
                and span["attributes"].get("tool_call_seq")
                == drop_tool_call_seq
            ):
                continue
            kept.append(line)
        spans_path.write_text("\n".join(kept) + "\n", encoding="utf-8")

    return trace_root, snapshotter, workspace_dir


def _build_replayer(
    trace_root: Path,
    snapshotter: WorkspaceSnapshotter,
    store: SQLiteStateStore,
    registry: FakeTools,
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

    def llm_factory():
        return ScriptedLLM([])

    return TrajectoryReplayer(
        trace_root=trace_root,
        runtime_factory=runtime_factory,
        tool_registry=registry,
        sandbox_manager=object(),
        snapshotter_factory=snapshotter_factory,
        llm_factory=llm_factory,
    )


async def test_mock_replay_reuses_recorded_tool_outputs(tmp_path: Path) -> None:
    trace_root, snapshotter, workspace_dir = _copy_fixture(
        tmp_path, drop_tool_call_seq=None
    )
    registry = FakeTools()
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_replayer(trace_root, snapshotter, store, registry)

        (workspace_dir / "state.txt").write_text("dirty\n", encoding="utf-8")
        first = await replayer.replay(
            "trace-mini", ReplayMode.DETERMINISTIC_MOCK, llm_mode="recorded"
        )
        assert (workspace_dir / "state.txt").read_text(encoding="utf-8") == (
            "initial\n"
        )

        (workspace_dir / "state.txt").write_text("dirty-again\n", encoding="utf-8")
        second = await replayer.replay(
            "trace-mini", ReplayMode.DETERMINISTIC_MOCK, llm_mode="recorded"
        )
    finally:
        store.close()

    assert first.status == "ok"
    assert second.status == "ok"
    assert first.mismatches == []
    assert second.mismatches == []
    assert first.tool_calls == 2
    assert second.tool_calls == 2
    assert first.final_state == "COMPLETED"
    assert second.final_state == "COMPLETED"
    assert first.total_tokens == 60
    assert second.total_tokens == 60
    assert first.total_cost == pytest.approx(0.003)
    assert first.duration_ms >= 0
    assert first.recovery_ms >= 0
    # Boundary proof: replay never reached the base registry's execute.
    assert registry.executions == []
    assert (workspace_dir / "state.txt").read_text(encoding="utf-8") == (
        "initial\n"
    )


async def test_missing_recorded_output_fails_loudly(tmp_path: Path) -> None:
    trace_root, snapshotter, workspace_dir = _copy_fixture(
        tmp_path, drop_tool_call_seq=2
    )
    registry = FakeTools()
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_replayer(trace_root, snapshotter, store, registry)
        with pytest.raises(HarnessError) as excinfo:
            await replayer.replay(
                "trace-mini",
                ReplayMode.DETERMINISTIC_MOCK,
                llm_mode="recorded",
            )
    finally:
        store.close()

    assert excinfo.value.code == "replay_tool_output_missing"
    assert registry.executions == []
    assert (workspace_dir / "state.txt").read_text(encoding="utf-8") == (
        "initial\n"
    )


async def test_missing_recorded_llm_output_fails_loudly(tmp_path: Path) -> None:
    trace_root, snapshotter, _ = _copy_fixture(
        tmp_path, drop_tool_call_seq=None
    )
    spans_path = trace_root / "trace-mini" / "spans.jsonl"
    kept = [
        line
        for line in spans_path.read_text(encoding="utf-8").splitlines()
        if json.loads(line)["span_id"] != "span-llm-3"
    ]
    spans_path.write_text("\n".join(kept) + "\n", encoding="utf-8")

    registry = FakeTools()
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_replayer(trace_root, snapshotter, store, registry)
        with pytest.raises(HarnessError) as excinfo:
            await replayer.replay(
                "trace-mini",
                ReplayMode.DETERMINISTIC_MOCK,
                llm_mode="recorded",
            )
    finally:
        store.close()

    assert excinfo.value.code == "replay_llm_output_missing"


async def test_sandbox_live_is_explicitly_not_implemented(tmp_path: Path) -> None:
    trace_root, snapshotter, _ = _copy_fixture(
        tmp_path, drop_tool_call_seq=None
    )
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_replayer(
            trace_root, snapshotter, store, FakeTools()
        )
        with pytest.raises(HarnessError) as excinfo:
            await replayer.replay("trace-mini", ReplayMode.SANDBOX_LIVE)
    finally:
        store.close()

    assert excinfo.value.code == "replay_mode_not_implemented"


def test_replay_result_forbids_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        ReplayResult(
            trace_id="trace-mini",
            mode=ReplayMode.DETERMINISTIC_MOCK,
            status="ok",
            final_state="COMPLETED",
            unexpected=True,
        )
