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

    def git(
        self, *args: str, check: bool = True, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Run git against the shadow repo, or inside a linked worktree when ``cwd`` is given."""
        if cwd is not None:
            command = ["git", "-C", str(cwd), *args]
        else:
            command = ["git", f"--git-dir={self.git_dir}", f"--work-tree={self.workspace_dir}", *args]
        return subprocess.run(command, check=check, capture_output=True, text=True)

    def _git(
        self, *args: str, check: bool = True, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.git(*args, check=check, cwd=cwd)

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

    def _resolve_commit(self, ref: str) -> str:
        resolved = self._git(
            "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}", check=False
        )
        if resolved.returncode != 0:
            raise HarnessError("checkpoint_not_found", f"commit {ref} not found")
        return resolved.stdout.strip()

    def _rollback_locked(self, commit_hash: str) -> None:
        resolved = self._resolve_commit(commit_hash)
        self._git("reset", "--hard", resolved)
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

    def rollback_to(self, commit_hash: str) -> None:
        with self.lock:
            self._rollback_locked(commit_hash)

    def rollback_to_step(self, step_id: str) -> None:
        with self.lock:
            for checkpoint in self._list_checkpoints_locked():
                if checkpoint.step_id == step_id:
                    self._rollback_locked(checkpoint.commit_hash)
                    return
        raise HarnessError("checkpoint_not_found", f"step {step_id} not found")

    def get_diff(self, from_hash: str, to_hash: str) -> str:
        to_commit = self._resolve_commit(to_hash)
        if from_hash:
            from_commit = self._resolve_commit(from_hash)
            return self._git("diff", "--unified=3", "--no-color", from_commit, to_commit).stdout
        return self._git("show", "--format=", "--unified=3", to_commit).stdout

    def list_checkpoints(self) -> list[Checkpoint]:
        with self.lock:
            return self._list_checkpoints_locked()

    def _list_checkpoints_locked(self) -> list[Checkpoint]:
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
