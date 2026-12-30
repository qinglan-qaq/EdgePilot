"""Replay integrity checks for manifests, span hashes and commit graphs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from pathlib import Path

import pytest

from eval.recorder import TraceRecorder
from eval.replayer import (
    ReplayMode,
    _TraceManifest,
    _load_trace,
    _validate_commit_graph,
)
from runtime.models import HarnessError
from workspace.snapshot import WorkspaceSnapshotter

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "trace-mini"


def _copy_fixture(tmp_path: Path) -> Path:
    trace_root = tmp_path / "traces"
    shutil.copytree(_FIXTURE, trace_root / "trace-mini")
    return trace_root


def test_dropped_spans_manifest_is_rejected(tmp_path: Path) -> None:
    trace_root = _copy_fixture(tmp_path)
    manifest_path = trace_root / "trace-mini" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["dropped_spans"] = 2
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(HarnessError) as excinfo:
        _load_trace(trace_root, "trace-mini")

    assert excinfo.value.code == "replay_trace_incomplete"
    assert excinfo.value.detail["dropped_spans"] == 2


def test_manifest_requires_supported_version(tmp_path: Path) -> None:
    trace_root = _copy_fixture(tmp_path)
    manifest_path = trace_root / "trace-mini" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["omni_version"] = "9.9.9"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(HarnessError) as excinfo:
        _load_trace(trace_root, "trace-mini")

    assert excinfo.value.code == "replay_manifest_unsupported_version"


def test_manifest_requires_run_id(tmp_path: Path) -> None:
    trace_root = _copy_fixture(tmp_path)
    manifest_path = trace_root / "trace-mini" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("run_id")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(HarnessError) as excinfo:
        _load_trace(trace_root, "trace-mini")

    assert excinfo.value.code == "replay_manifest_invalid"


async def test_recorder_writes_spans_hash_and_tamper_is_rejected(
    tmp_path: Path,
) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-1", "ws-1", "base")
    async with recorder.span(trace_id, "LLM_CALL", "plan") as handle:
        handle.output = {"content": "ok"}
    await recorder.close(trace_id, "COMPLETED", "final")

    manifest = json.loads(
        (tmp_path / trace_id / "manifest.json").read_text(encoding="utf-8")
    )
    spans_bytes = (tmp_path / trace_id / "spans.jsonl").read_bytes()
    assert manifest["spans_sha256"] == hashlib.sha256(spans_bytes).hexdigest()
    _load_trace(tmp_path, trace_id)

    spans_path = tmp_path / trace_id / "spans.jsonl"
    spans_path.write_bytes(spans_bytes + b'{"tampered": true}\n')

    with pytest.raises(HarnessError) as excinfo:
        _load_trace(tmp_path, trace_id)

    assert excinfo.value.code == "replay_trace_integrity"


def test_commit_graph_rejects_missing_and_unrelated_commit(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "state.txt").write_text("one\n", encoding="utf-8")
    snapshotter = WorkspaceSnapshotter(
        workspace, metadata_root=tmp_path / "meta"
    )
    initial = snapshotter.init()
    (workspace / "state.txt").write_text("two\n", encoding="utf-8")
    final = snapshotter.create_checkpoint("two").commit_hash

    manifest = _TraceManifest(
        trace_id="t",
        run_id="r",
        workspace_id="ws",
        initial_commit=initial,
        final_commit=final,
        status="COMPLETED",
        omni_version="0.1.0",
    )
    _validate_commit_graph(manifest, snapshotter.git)

    missing_initial = manifest.model_copy(
        update={"initial_commit": "deadbeef" * 5}
    )
    with pytest.raises(HarnessError) as excinfo:
        _validate_commit_graph(missing_initial, snapshotter.git)
    assert excinfo.value.code == "replay_worktree_failed"

    missing_final = manifest.model_copy(
        update={"final_commit": "deadbeef" * 5}
    )
    with pytest.raises(HarnessError) as excinfo:
        _validate_commit_graph(missing_final, snapshotter.git)
    assert excinfo.value.code == "replay_worktree_failed"

    # A final commit that exists but is not a descendant of initial must fail.
    class _UnrelatedRunner:
        def __call__(self, *args: str, **kwargs):
            completed = type(
                "Completed", (), {"returncode": 0, "stdout": "abc\n", "stderr": ""}
            )()
            if args[:2] == ("merge-base", "--is-ancestor"):
                completed.returncode = 1
            return completed

    with pytest.raises(HarnessError) as excinfo:
        _validate_commit_graph(manifest, _UnrelatedRunner())
    assert excinfo.value.code == "replay_worktree_failed"
