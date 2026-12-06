"""Deterministic mock replay through the public replayer seam (P4 Task 3).

The trace fixture is copied out of the repository so a real temporary Git
commit/workspace id can replace the fixed values; the committed fixture itself
never contains a machine-specific hash.  All tool execution goes through a
boundary fake registry whose execution list proves no real side effect ran.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from eval.models import SpanRecord
from eval.recorder import TraceRecorder
from eval.replayer import (
    ReplayMode,
    ReplayResult,
    TrajectoryReplayer,
    _final_replay_spans,
    _recorded_llm_responses,
    _tool_index,
)
from runtime.barge_in import InterruptMode, InterruptRequest
from runtime.engine import HarnessRuntime
from runtime.models import HarnessError, LLMResponse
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
    *,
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

    if llm_factory is None:
        llm_factory = lambda: ScriptedLLM([])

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
        # Mock replay must not restore the live workspace, so the uncommitted
        # bytes survive the replay untouched.
        assert (workspace_dir / "state.txt").read_text(encoding="utf-8") == (
            "dirty\n"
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
    assert first.total_cost is None
    assert second.total_cost is None
    assert first.duration_ms >= 0
    assert first.recovery_ms >= 0
    # Boundary proof: replay never reached the base registry's execute.
    assert registry.executions == []
    assert (workspace_dir / "state.txt").read_text(encoding="utf-8") == (
        "dirty-again\n"
    )


async def test_mock_replay_does_not_mutate_live_workspace(
    tmp_path: Path,
) -> None:
    trace_root, snapshotter, workspace_dir = _copy_fixture(
        tmp_path, drop_tool_call_seq=None
    )
    dirty = workspace_dir / "dirty.txt"
    dirty.write_bytes(b"uncommitted\n")
    head_before = snapshotter.current_head()

    registry = FakeTools()
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_replayer(trace_root, snapshotter, store, registry)
        result = await replayer.replay(
            "trace-mini", ReplayMode.DETERMINISTIC_MOCK, llm_mode="recorded"
        )
    finally:
        store.close()

    assert result.status == "ok", result.mismatches
    assert registry.executions == []
    # The real workspace is byte-for-byte unchanged: no reset, no clean.
    assert snapshotter.current_head() == head_before
    assert dirty.read_bytes() == b"uncommitted\n"
    assert (workspace_dir / "state.txt").read_text(encoding="utf-8") == (
        "initial\n"
    )

    # The first initialization rollback is the only one allowed.
    from eval.replayer import _ReadOnlyReplayWorkspace

    workspace = _ReadOnlyReplayWorkspace(head_before)
    workspace.rollback_to(head_before)
    for target in ("other-commit", head_before):
        with pytest.raises(HarnessError) as excinfo:
            workspace.rollback_to(target)
        assert excinfo.value.code == "replay_workspace_not_isolated"


async def test_mock_replay_never_calls_live_snapshotter_factory(
    tmp_path: Path,
) -> None:
    trace_root, _snapshotter, _workspace_dir = _copy_fixture(
        tmp_path, drop_tool_call_seq=None
    )
    calls: list[str] = []

    def snapshotter_factory(workspace_id: str):
        calls.append(workspace_id)
        raise AssertionError("mock replay must not call snapshotter_factory")

    registry = FakeTools()
    store = SQLiteStateStore(tmp_path / "state.db")

    def runtime_factory(*, tools, llm, workspace=None):
        return HarnessRuntime(
            store=store,
            llm=llm,
            tools=tools,
            workspace=workspace,
            sandbox=object(),
        )

    try:
        replayer = TrajectoryReplayer(
            trace_root=trace_root,
            runtime_factory=runtime_factory,
            tool_registry=registry,
            sandbox_manager=object(),
            snapshotter_factory=snapshotter_factory,
            llm_factory=lambda: ScriptedLLM([]),
        )
        result = await replayer.replay(
            "trace-mini", ReplayMode.DETERMINISTIC_MOCK, llm_mode="recorded"
        )
    finally:
        store.close()

    assert result.status == "ok", result.mismatches
    assert calls == []


async def test_mock_replay_refuses_mutating_mock_factory(
    tmp_path: Path,
) -> None:
    trace_root, _snapshotter, _workspace_dir = _copy_fixture(
        tmp_path, drop_tool_call_seq=None
    )
    live_calls: list[str] = []
    mock_calls: list[str] = []

    def live_factory(workspace_id: str):
        live_calls.append(workspace_id)
        raise AssertionError("mock replay must not call snapshotter_factory")

    def mock_factory(workspace_id: str):
        mock_calls.append(workspace_id)
        return SimpleNamespace(mutates_workspace=True)

    registry = FakeTools()
    store = SQLiteStateStore(tmp_path / "state.db")

    def runtime_factory(*, tools, llm, workspace=None):
        raise AssertionError("mutating mock factory must fail before runtime")

    try:
        replayer = TrajectoryReplayer(
            trace_root=trace_root,
            runtime_factory=runtime_factory,
            tool_registry=registry,
            sandbox_manager=object(),
            snapshotter_factory=live_factory,
            llm_factory=lambda: ScriptedLLM([]),
            mock_snapshotter_factory=mock_factory,
        )
        with pytest.raises(HarnessError) as excinfo:
            await replayer.replay(
                "trace-mini",
                ReplayMode.DETERMINISTIC_MOCK,
                llm_mode="recorded",
            )
    finally:
        store.close()

    assert excinfo.value.code == "replay_workspace_not_isolated"
    assert mock_calls == ["replay-workspace"]
    assert live_calls == []


async def test_mock_live_llm_uses_live_cost_and_skips_output_comparison(
    tmp_path: Path,
) -> None:
    trace_root, snapshotter, _workspace_dir = _copy_fixture(
        tmp_path, drop_tool_call_seq=None
    )
    registry = FakeTools()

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

    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_replayer(
            trace_root,
            snapshotter,
            store,
            registry,
            llm_factory=llm_factory,
        )
        result = await replayer.replay(
            "trace-mini",
            ReplayMode.DETERMINISTIC_MOCK,
            llm_mode="live",
        )
    finally:
        store.close()

    assert result.status == "ok", result.mismatches
    assert result.mismatches == []
    assert result.final_state == "COMPLETED"
    assert result.tool_calls == 2
    assert result.tool_errors == 0
    assert result.total_tokens == 27
    assert result.total_cost == pytest.approx(0.875)


async def test_mock_live_llm_factory_receives_label(
    tmp_path: Path,
) -> None:
    trace_root, snapshotter, _workspace_dir = _copy_fixture(
        tmp_path, drop_tool_call_seq=None
    )
    registry = FakeTools()
    seen: dict = {}

    def llm_factory(label=None):
        seen["label"] = label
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
                    usage={"total_tokens": 7},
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
                    usage={"total_tokens": 11},
                ),
            ]
        )

    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_replayer(
            trace_root,
            snapshotter,
            store,
            registry,
            llm_factory=llm_factory,
        )
        result = await replayer.replay(
            "trace-mini",
            ReplayMode.DETERMINISTIC_MOCK,
            llm_mode="live",
            llm_label="candidate-v2",
        )
    finally:
        store.close()

    assert result.status == "ok", result.mismatches
    assert seen["label"] == "candidate-v2"


def _labeled_live_llm(label: str) -> ScriptedLLM:
    """Live LLM whose token totals encode the label used to build it."""
    tokens = len(label)
    return ScriptedLLM(
        [
            LLMResponse(
                tool_calls=[
                    {"id": "l1", "name": "echo", "arguments": {"text": "hello"}}
                ],
                usage={"total_tokens": tokens},
            ),
            LLMResponse(
                tool_calls=[
                    {
                        "id": "l2",
                        "name": "write",
                        "arguments": {"path": "notes.txt", "content": "recorded"},
                    }
                ],
                usage={"total_tokens": tokens},
            ),
            LLMResponse(
                content=f"live-done-{label}",
                usage={"total_tokens": tokens},
            ),
        ]
    )


async def _replay_live_with_factory(
    tmp_path: Path,
    llm_factory,
    *,
    llm_mode: str = "live",
    llm_label: str | None = None,
) -> ReplayResult:
    trace_root, snapshotter, _workspace_dir = _copy_fixture(
        tmp_path, drop_tool_call_seq=None
    )
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_replayer(
            trace_root,
            snapshotter,
            store,
            FakeTools(),
            llm_factory=llm_factory,
        )
        return await replayer.replay(
            "trace-mini",
            ReplayMode.DETERMINISTIC_MOCK,
            llm_mode=llm_mode,
            llm_label=llm_label,
        )
    finally:
        store.close()


async def test_mock_live_llm_var_keyword_factory_receives_label(
    tmp_path: Path,
) -> None:
    seen: dict = {}

    def llm_factory(**kwargs):
        seen.update(kwargs)
        return _labeled_live_llm(kwargs["label"])

    result = await _replay_live_with_factory(
        tmp_path, llm_factory, llm_label="candidate-v2"
    )

    assert result.status == "ok", result.mismatches
    assert seen == {"label": "candidate-v2"}
    assert result.total_tokens == 3 * len("candidate-v2")


async def test_mock_live_llm_keyword_only_label_factory_receives_label(
    tmp_path: Path,
) -> None:
    seen: dict = {}

    def llm_factory(*, label):
        seen["label"] = label
        return _labeled_live_llm(label)

    result = await _replay_live_with_factory(
        tmp_path, llm_factory, llm_label="baseline-v1"
    )

    assert result.status == "ok", result.mismatches
    assert seen["label"] == "baseline-v1"
    assert result.total_tokens == 3 * len("baseline-v1")


async def test_mock_live_llm_none_label_keeps_factory_default(
    tmp_path: Path,
) -> None:
    seen: dict = {}

    def llm_factory(model="default"):
        seen["model"] = model
        return _labeled_live_llm(model)

    result = await _replay_live_with_factory(
        tmp_path, llm_factory, llm_label=None
    )

    assert result.status == "ok", result.mismatches
    assert seen["model"] == "default"
    assert result.total_tokens == 3 * len("default")


async def test_recorded_mode_never_resolves_llm_factory(
    tmp_path: Path,
) -> None:
    calls: list[dict] = []

    def llm_factory(**kwargs):
        calls.append(kwargs)
        raise AssertionError("recorded mode must not resolve the factory")

    result = await _replay_live_with_factory(
        tmp_path,
        llm_factory,
        llm_mode="recorded",
        llm_label="ignored-label",
    )

    assert result.status == "ok", result.mismatches
    assert calls == []
    assert result.total_tokens == 60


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


def test_replay_result_forbids_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        ReplayResult(
            trace_id="trace-mini",
            mode=ReplayMode.DETERMINISTIC_MOCK,
            status="ok",
            final_state="COMPLETED",
            unexpected=True,
        )


def _rewrite_spans(trace_root: Path, transform) -> None:
    spans_path = trace_root / "trace-mini" / "spans.jsonl"
    lines = []
    for line in spans_path.read_text(encoding="utf-8").splitlines():
        span = json.loads(line)
        transform(span)
        lines.append(json.dumps(span))
    spans_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.mark.parametrize("empty_output", [None, {}])
async def test_recorded_llm_output_missing_is_loud(
    tmp_path: Path, empty_output
) -> None:
    trace_root, snapshotter, _ = _copy_fixture(
        tmp_path, drop_tool_call_seq=None
    )

    def blank_last_llm(span: dict) -> None:
        if span["span_id"] == "span-llm-3":
            span["output"] = empty_output

    _rewrite_spans(trace_root, blank_last_llm)
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_replayer(
            trace_root, snapshotter, store, FakeTools()
        )
        with pytest.raises(HarnessError) as excinfo:
            await replayer.replay(
                "trace-mini",
                ReplayMode.DETERMINISTIC_MOCK,
                llm_mode="recorded",
            )
    finally:
        store.close()

    assert excinfo.value.code == "replay_llm_output_missing"
    assert "span-llm-3" in str(excinfo.value)


async def test_total_cost_is_summed_only_when_every_usage_has_cost(
    tmp_path: Path,
) -> None:
    trace_root, snapshotter, _ = _copy_fixture(
        tmp_path, drop_tool_call_seq=None
    )

    def add_last_cost(span: dict) -> None:
        if span["span_id"] != "span-llm-3":
            return
        span["output"]["usage"]["cost"] = 0.004
        span["token_usage"]["cost"] = 0.004

    _rewrite_spans(trace_root, add_last_cost)
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_replayer(
            trace_root, snapshotter, store, FakeTools()
        )
        result = await replayer.replay(
            "trace-mini", ReplayMode.DETERMINISTIC_MOCK, llm_mode="recorded"
        )
    finally:
        store.close()

    assert result.status == "ok"
    assert result.total_cost == pytest.approx(0.007)


async def test_replay_uses_sanitized_tool_args_hash(tmp_path: Path) -> None:
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    (workspace_dir / "state.txt").write_text("initial\n", encoding="utf-8")
    snapshotter = WorkspaceSnapshotter(
        workspace_dir, metadata_root=tmp_path / "meta"
    )
    initial_commit = snapshotter.init()

    trace_root = tmp_path / "traces"
    recorder = TraceRecorder(trace_root)
    trace_id = await recorder.start_trace(
        "run-secret", "ws-secret", initial_commit
    )
    secret = "sk-live-REPLAY-SECRET-0123456789"
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        runtime = HarnessRuntime(
            store=store,
            llm=ScriptedLLM(
                [
                    LLMResponse(
                        tool_calls=[
                            {
                                "id": "t1",
                                "name": "echo",
                                "arguments": {"token": secret, "path": "x"},
                            }
                        ],
                        usage={"total_tokens": 3},
                    ),
                    LLMResponse(
                        content="done", usage={"total_tokens": 5}
                    ),
                ]
            ),
            tools=FakeTools(),
            workspace=snapshotter,
            sandbox=object(),
            tracer=recorder,
        )
        recorded = await runtime.start(
            {"goal": "secret args"}, run_id="run-secret", trace_id=trace_id
        )
        await recorder.close(
            trace_id, "COMPLETED", snapshotter.current_head()
        )
    finally:
        store.close()

    assert recorded.status.value == "COMPLETED"
    spans_text = (trace_root / trace_id / "spans.jsonl").read_text(
        encoding="utf-8"
    )
    assert secret not in spans_text
    for artifact in (trace_root / trace_id / "artifacts").iterdir():
        assert secret not in artifact.read_text(encoding="utf-8")

    registry = FakeTools()
    replay_store = SQLiteStateStore(tmp_path / "replay.db")

    def runtime_factory(*, tools, llm, workspace=None):
        return HarnessRuntime(
            store=replay_store,
            llm=llm,
            tools=tools,
            workspace=workspace,
            sandbox=object(),
        )

    def snapshotter_factory(workspace_id: str) -> WorkspaceSnapshotter:
        return WorkspaceSnapshotter(
            workspace_dir, metadata_root=tmp_path / "meta"
        )

    try:
        replayer = TrajectoryReplayer(
            trace_root=trace_root,
            runtime_factory=runtime_factory,
            tool_registry=registry,
            sandbox_manager=object(),
            snapshotter_factory=snapshotter_factory,
            llm_factory=lambda: ScriptedLLM([]),
        )
        result = await replayer.replay(
            trace_id, ReplayMode.DETERMINISTIC_MOCK, llm_mode="recorded"
        )
    finally:
        replay_store.close()

    assert result.status == "ok"
    assert result.mismatches == []
    assert result.tool_calls == 1
    assert registry.executions == []


def _insert_span_after(
    trace_root: Path, after_span_id: str, span: dict
) -> None:
    spans_path = trace_root / "trace-mini" / "spans.jsonl"
    out: list[str] = []
    for line in spans_path.read_text(encoding="utf-8").splitlines():
        out.append(line)
        if json.loads(line)["span_id"] == after_span_id:
            out.append(json.dumps(span))
    spans_path.write_text("\n".join(out) + "\n", encoding="utf-8")


async def test_replay_skips_cancelled_llm_span_between_ok_spans(
    tmp_path: Path,
) -> None:
    trace_root, snapshotter, _ = _copy_fixture(
        tmp_path, drop_tool_call_seq=None
    )
    _insert_span_after(
        trace_root,
        "span-llm-2",
        {
            "trace_id": "trace-mini",
            "span_id": "span-llm-cancelled",
            "parent_span_id": None,
            "type": "LLM_CALL",
            "name": "fixture-run:plan-1-cancelled",
            "start_time": "2026-01-01T00:00:02.500000+00:00",
            "end_time": "2026-01-01T00:00:02.600000+00:00",
            "duration_ms": 100,
            "status": "cancelled",
            "input": {"run_id": "fixture-run"},
            "output": None,
            "token_usage": {"total_tokens": 999},
            "attributes": {},
        },
    )
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        replayer = _build_replayer(
            trace_root, snapshotter, store, FakeTools()
        )
        result = await replayer.replay(
            "trace-mini", ReplayMode.DETERMINISTIC_MOCK, llm_mode="recorded"
        )
    finally:
        store.close()

    assert result.status == "ok"
    assert result.mismatches == []
    assert result.tool_calls == 2
    assert result.total_tokens == 60


async def test_replay_artifact_marker_args(tmp_path: Path) -> None:
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    (workspace_dir / "state.txt").write_text("initial\n", encoding="utf-8")
    snapshotter = WorkspaceSnapshotter(
        workspace_dir, metadata_root=tmp_path / "meta"
    )
    initial_commit = snapshotter.init()

    trace_root = tmp_path / "traces"
    recorder = TraceRecorder(trace_root)
    trace_id = await recorder.start_trace(
        "run-artifact", "ws-artifact", initial_commit
    )
    secret = "sk-live-ARTIFACT-SECRET-0123456789"
    large = "begin " + "x" * 20000 + " " + secret
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        runtime = HarnessRuntime(
            store=store,
            llm=ScriptedLLM(
                [
                    LLMResponse(
                        tool_calls=[
                            {
                                "id": "t1",
                                "name": "echo",
                                "arguments": {
                                    "content": large,
                                    "token": secret,
                                },
                            }
                        ],
                        usage={"total_tokens": 3},
                    ),
                    LLMResponse(
                        content="done", usage={"total_tokens": 5}
                    ),
                ]
            ),
            tools=FakeTools(),
            workspace=snapshotter,
            sandbox=object(),
            tracer=recorder,
        )
        recorded = await runtime.start(
            {"goal": "large artifact args"},
            run_id="run-artifact",
            trace_id=trace_id,
        )
        await recorder.close(
            trace_id, "COMPLETED", snapshotter.current_head()
        )
    finally:
        store.close()

    assert recorded.status.value == "COMPLETED"
    spans_text = (trace_root / trace_id / "spans.jsonl").read_text(
        encoding="utf-8"
    )
    assert secret not in spans_text
    for artifact in (trace_root / trace_id / "artifacts").iterdir():
        assert secret not in artifact.read_text(encoding="utf-8")

    registry = FakeTools()
    replay_store = SQLiteStateStore(tmp_path / "replay.db")

    def runtime_factory(*, tools, llm, workspace=None):
        return HarnessRuntime(
            store=replay_store,
            llm=llm,
            tools=tools,
            workspace=workspace,
            sandbox=object(),
        )

    def snapshotter_factory(workspace_id: str) -> WorkspaceSnapshotter:
        return WorkspaceSnapshotter(
            workspace_dir, metadata_root=tmp_path / "meta"
        )

    try:
        replayer = TrajectoryReplayer(
            trace_root=trace_root,
            runtime_factory=runtime_factory,
            tool_registry=registry,
            sandbox_manager=object(),
            snapshotter_factory=snapshotter_factory,
            llm_factory=lambda: ScriptedLLM([]),
        )
        result = await replayer.replay(
            trace_id, ReplayMode.DETERMINISTIC_MOCK, llm_mode="recorded"
        )
    finally:
        replay_store.close()

    assert result.status == "ok"
    assert result.mismatches == []
    assert result.tool_calls == 1
    assert registry.executions == []


class _GatedFirstLLM:
    """First LLM call blocks so a barge-in can cancel it."""

    def __init__(self, responses: list[LLMResponse]) -> None:
        self.responses = list(responses)
        self.calls = 0
        self.entered = asyncio.Event()

    async def complete(self, messages, tools, *, run_id: str, step_id: str):
        self.calls += 1
        if self.calls == 1:
            self.entered.set()
            await asyncio.Event().wait()
        return self.responses.pop(0)


async def test_interrupted_llm_span_is_cancelled_and_replay_skips_it(
    tmp_path: Path,
) -> None:
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    (workspace_dir / "state.txt").write_text("initial\n", encoding="utf-8")
    snapshotter = WorkspaceSnapshotter(
        workspace_dir, metadata_root=tmp_path / "meta"
    )
    initial_commit = snapshotter.init()

    trace_root = tmp_path / "traces"
    recorder = TraceRecorder(trace_root)
    trace_id = await recorder.start_trace(
        "run-llm-int", "ws-llm-int", initial_commit
    )
    store = SQLiteStateStore(tmp_path / "state.db")
    llm = _GatedFirstLLM(
        [
            LLMResponse(
                tool_calls=[
                    {"id": "t1", "name": "echo", "arguments": {"n": 1}}
                ],
                usage={"total_tokens": 3},
            ),
            LLMResponse(content="done", usage={"total_tokens": 5}),
        ]
    )
    try:
        runtime = HarnessRuntime(
            store=store,
            llm=llm,
            tools=FakeTools(),
            workspace=snapshotter,
            sandbox=object(),
            tracer=recorder,
        )
        task = asyncio.create_task(
            runtime.start(
                {"goal": "interrupted LLM"},
                run_id="run-llm-int",
                trace_id=trace_id,
            )
        )
        await asyncio.wait_for(llm.entered.wait(), timeout=10)
        await runtime.interrupt(
            "run-llm-int",
            InterruptRequest(
                instruction="keep going",
                mode=InterruptMode.APPEND_CONSTRAINT,
            ),
        )
        recorded = await asyncio.wait_for(task, timeout=30)
        await recorder.close(
            trace_id, "COMPLETED", snapshotter.current_head()
        )
    finally:
        store.close()

    assert recorded.status.value == "COMPLETED"
    spans = [
        json.loads(line)
        for line in (trace_root / trace_id / "spans.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    cancelled_llm = [
        span
        for span in spans
        if span["type"] == "LLM_CALL" and span["status"] == "cancelled"
    ]
    assert len(cancelled_llm) == 1
    assert cancelled_llm[0]["output"] == {"interrupted": True}

    registry = FakeTools()
    replay_store = SQLiteStateStore(tmp_path / "replay.db")

    def runtime_factory(*, tools, llm, workspace=None):
        return HarnessRuntime(
            store=replay_store,
            llm=llm,
            tools=tools,
            workspace=workspace,
            sandbox=object(),
        )

    def snapshotter_factory(workspace_id: str) -> WorkspaceSnapshotter:
        return WorkspaceSnapshotter(
            workspace_dir, metadata_root=tmp_path / "meta"
        )

    try:
        replayer = TrajectoryReplayer(
            trace_root=trace_root,
            runtime_factory=runtime_factory,
            tool_registry=registry,
            sandbox_manager=object(),
            snapshotter_factory=snapshotter_factory,
            llm_factory=lambda: ScriptedLLM([]),
        )
        result = await replayer.replay(
            trace_id, ReplayMode.DETERMINISTIC_MOCK, llm_mode="recorded"
        )
    finally:
        replay_store.close()

    assert result.status == "ok"
    assert result.mismatches == []
    assert result.tool_calls == 1
    assert result.total_tokens == 8
    assert registry.executions == []


# -- rewind trajectory filtering ------------------------------------------

_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
_SPAN_COUNTER = 0


def _synthetic_span(
    span_type: str,
    name: str,
    second: int,
    *,
    status: str = "ok",
    step_id: str | None = None,
    args_hash: str | None = None,
    seq: int | None = None,
    input: dict | None = None,
) -> SpanRecord:
    global _SPAN_COUNTER
    _SPAN_COUNTER += 1
    attributes: dict = {}
    if step_id is not None:
        attributes["step_id"] = step_id
    if args_hash is not None:
        attributes["args_hash"] = args_hash
    if seq is not None:
        attributes["tool_call_seq"] = seq
    start = _T0 + timedelta(seconds=second)
    return SpanRecord(
        trace_id="trace-rewind",
        span_id=f"s{_SPAN_COUNTER:04d}",
        type=span_type,
        name=name,
        start_time=start,
        end_time=start + timedelta(milliseconds=1),
        duration_ms=1,
        status=status,
        input=input or {},
        output=(
            {"ok": True, "data": {}}
            if span_type == "TOOL_EXEC" and status == "ok"
            else {"content": name, "tool_calls": [], "usage": {}}
            if span_type == "LLM_CALL"
            else None
        ),
        attributes=attributes,
    )


def _rewind_fixture() -> list[SpanRecord]:
    return [
        _synthetic_span("LLM_CALL", "plan-0", 0),
        _synthetic_span(
            "TOOL_EXEC", "harness.exec", 1,
            step_id="call-mock-step-1", args_hash="a", seq=1,
        ),
        _synthetic_span("LLM_CALL", "plan-1", 2),
        _synthetic_span(
            "TOOL_EXEC", "harness.write_file", 3,
            step_id="call-mock-step-2", args_hash="b", seq=2,
        ),
        _synthetic_span("LLM_CALL", "plan-2", 4),
        _synthetic_span(
            "TOOL_EXEC", "harness.exec", 5,
            status="cancelled", step_id="call-mock-step-3",
        ),
        _synthetic_span(
            "INTERRUPT", "barge_in", 6,
            input={
                "action": "rewind_and_branch",
                "rewound_to_step_id": "call-mock-step-2",
            },
        ),
        _synthetic_span("LLM_CALL", "plan-1", 7),
        _synthetic_span(
            "TOOL_EXEC", "harness.write_file", 8,
            step_id="call-mock-step-2", args_hash="b", seq=3,
        ),
        _synthetic_span("LLM_CALL", "plan-2", 9),
        _synthetic_span(
            "TOOL_EXEC", "harness.exec", 10,
            step_id="call-mock-step-3", args_hash="c", seq=4,
        ),
        _synthetic_span("LLM_CALL", "plan-3", 11),
        _synthetic_span(
            "TOOL_EXEC", "harness.read_file", 12,
            step_id="call-mock-step-4", args_hash="d", seq=5,
        ),
        _synthetic_span("LLM_CALL", "plan-4", 13),
    ]


def test_rewind_trace_is_reduced_to_the_final_trajectory() -> None:
    spans = _rewind_fixture()

    replay_spans = _final_replay_spans(spans)

    # plan0, exec1, plan1 (pre), then the post-rewind re-execution only.
    assert [span.type for span in replay_spans] == [
        "LLM_CALL",
        "TOOL_EXEC",
        "LLM_CALL",
        "TOOL_EXEC",
        "LLM_CALL",
        "TOOL_EXEC",
        "LLM_CALL",
        "TOOL_EXEC",
        "LLM_CALL",
    ]
    assert len(_recorded_llm_responses(replay_spans)) == 5

    index = _tool_index(replay_spans)
    assert sorted(index) == [
        (1, "harness.exec", "a"),
        (2, "harness.write_file", "b"),
        (3, "harness.exec", "c"),
        (4, "harness.read_file", "d"),
    ]


def test_linear_trace_is_not_rewritten() -> None:
    spans = _rewind_fixture()[:6]
    assert _final_replay_spans(spans) == spans


def test_rewind_without_post_target_execution_falls_back_loudly() -> None:
    spans = _rewind_fixture()
    # Remove the pre-interrupt target tool: the trajectory cannot be anchored.
    broken = [
        span
        for span in spans
        if not (
            span.type == "TOOL_EXEC"
            and span.attributes.get("step_id") == "call-mock-step-2"
            and span.start_time < spans[6].start_time
        )
    ]
    with pytest.raises(HarnessError) as exc:
        _final_replay_spans(broken)
    assert exc.value.code == "replay_trace_invalid"


def test_rewind_uses_the_post_rewind_plan_not_the_pre_rewind_one() -> None:
    spans = _rewind_fixture()
    # Re-plan the target with a different assistant turn name/id.  The final
    # trajectory must carry the post plan into the replay, otherwise a changed
    # plan would execute the old tool against the new recorded output.
    interrupt = spans[6]
    replayed_plan = [
        span
        for span in spans
        if span.type == "LLM_CALL"
        and span.start_time >= interrupt.end_time
    ][0]
    replayed_plan.name = "plan-1b"
    replay_spans = _final_replay_spans(spans)
    assert [span.name for span in replay_spans if span.type == "LLM_CALL"] == [
        "plan-0",
        "plan-1b",
        "plan-2",
        "plan-3",
        "plan-4",
    ]
