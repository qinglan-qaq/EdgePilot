from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field

from .models import HarnessError

_EXCLUDE_PATTERNS = (
    ".harness_git/\n.harness_logs/\n.harness_worktrees/\n"
    "node_modules/\n.venv/\n__pycache__/\n*.pyc\ndist/\nbuild/\n"
    ".pytest_cache/\n.mypy_cache/\n.ruff_cache/\n*.log\n.harness_sync.db*\n"
)


class Checkpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_id: str
    commit_hash: str
    parent_hash: str | None
    noop: bool
    files_changed: int
    insertions: int
    deletions: int
    created_at: datetime
    metadata: dict = Field(default_factory=dict)


class WorkspaceSnapshotter:
    def __init__(self, workspace_dir: Path) -> None:
        self.workspace_dir = Path(workspace_dir)
        self.git_dir = self.workspace_dir / ".harness_git"
        self.lock = FileLock(str(self.git_dir / "harness.lock"))

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", f"--git-dir={self.git_dir}", f"--work-tree={self.workspace_dir}", *args],
            check=check,
            capture_output=True,
            text=True,
        )

    def init(self) -> str:
        self.git_dir.mkdir(parents=True, exist_ok=True)
        (self.git_dir / "info").mkdir(parents=True, exist_ok=True)
        (self.git_dir / "info" / "exclude").write_text(_EXCLUDE_PATTERNS, encoding="utf-8")
        with self.lock:
            if not (self.git_dir / "HEAD").exists():
                self._git("init")
                self._git("config", "user.email", "harness@local")
                self._git("config", "user.name", "OmniHarness")
                self._git("add", "-A")
                self._git("commit", "-m", "baseline", "--allow-empty")
            return self.current_head()

    def current_head(self) -> str:
        return self._git("rev-parse", "HEAD").stdout.strip()

    def create_checkpoint(self, step_id: str, metadata: dict | None = None) -> Checkpoint:
        with self.lock:
            self._git("add", "-A")
            diff = self._git("diff", "--cached", "--quiet", check=False)
            if diff.returncode > 1:
                raise HarnessError(
                    "checkpoint_failed",
                    f"git diff 失败: {diff.stderr.strip()}",
                    detail={"stderr": diff.stderr},
                )
            if diff.returncode == 0:
                return Checkpoint(
                    step_id=step_id,
                    commit_hash=self.current_head(),
                    parent_hash=None,
                    noop=True,
                    files_changed=0,
                    insertions=0,
                    deletions=0,
                    created_at=datetime.now(timezone.utc),
                    metadata=metadata or {},
                )
            parent = self.current_head()
            self._git("commit", "-m", f"checkpoint:{step_id}")
            commit = self.current_head()
            return Checkpoint(
                step_id=step_id,
                commit_hash=commit,
                parent_hash=parent,
                noop=False,
                files_changed=0,
                insertions=0,
                deletions=0,
                created_at=datetime.now(timezone.utc),
                metadata=metadata or {},
            )

    def create_checkpoint_hash(self, step_id: str, metadata: dict | None = None) -> str:
        return self.create_checkpoint(step_id, metadata).commit_hash

    def rollback_to(self, commit_hash: str) -> None:
        with self.lock:
            exists = self._git("cat-file", "-t", commit_hash, check=False)
            if exists.returncode != 0:
                raise HarnessError("checkpoint_not_found", f"commit {commit_hash} not found")
            self._git("reset", "--hard", commit_hash)
            self._git(
                "clean",
                "-fdx",
                "-e",
                ".git",
                "-e",
                ".harness_git",
                "-e",
                ".harness_logs",
                "-e",
                ".harness_worktrees",
                "-e",
                ".harness_sync.db",
                "-e",
                ".harness_sync.db-*",
            )

    def rollback_to_step(self, step_id: str) -> None:
        for checkpoint in self.list_checkpoints():
            if checkpoint.step_id == step_id:
                self.rollback_to(checkpoint.commit_hash)
                return
        raise HarnessError("checkpoint_not_found", f"step {step_id} not found")

    def get_diff(self, from_hash: str, to_hash: str) -> str:
        if from_hash:
            return self._git("diff", "--unified=3", "--no-color", from_hash, to_hash).stdout
        return self._git("show", "--format=", "--unified=3", to_hash).stdout

    def list_checkpoints(self) -> list[Checkpoint]:
        log = self._git("log", "--format=%H%x00%P%x00%s").stdout.splitlines()
        result: list[Checkpoint] = []
        for line in log:
            commit, parents, subject = line.split("\x00")
            if not subject.startswith("checkpoint:"):
                continue
            result.append(
                Checkpoint(
                    step_id=subject.split(":", 1)[1],
                    commit_hash=commit,
                    parent_hash=parents.split()[0] if parents else None,
                    noop=False,
                    files_changed=0,
                    insertions=0,
                    deletions=0,
                    created_at=datetime.now(timezone.utc),
                )
            )
        return result
