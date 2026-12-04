from pathlib import Path

from workspace.snapshot import WorkspaceSnapshotter


def test_checkpoint_without_changes_is_noop(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    first = snapshotter.create_checkpoint("step-1")

    second = snapshotter.create_checkpoint("step-1")

    assert second.noop is True
    assert second.commit_hash == first.commit_hash
