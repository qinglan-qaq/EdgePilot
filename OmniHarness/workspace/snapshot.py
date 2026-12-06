from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field

from .ledger import JsonLedger
from .models import HarnessError

_EXCLUDE_PATTERNS = (
    ".harness_git/\n.harness_logs/\n.harness_worktrees/\n"
    "node_modules/\n.venv/\n__pycache__/\n*.pyc\ndist/\nbuild/\n"
    ".pytest_cache/\n.mypy_cache/\n.ruff_cache/\n*.log\n.harness_sync.db*\n"
)


def default_metadata_root(workspace_dir: Path | None = None) -> Path:
    """Engine-private metadata root (never mounted into a sandbox)."""
    configured = os.environ.get("HARNESS_META_ROOT")
    if configured:
        return Path(configured)
    if workspace_dir is not None:
        try:
            Path(workspace_dir).resolve().relative_to(Path("/data/workspaces"))
        except (OSError, ValueError):
            return Path(workspace_dir).parent / ".harness_meta"
    return Path("/data/harness_meta")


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
    def __init__(self, workspace_dir: Path, metadata_root: Path | None = None) -> None:
        self.workspace_dir = Path(workspace_dir)
        if metadata_root is None:
            metadata_root = default_metadata_root(self.workspace_dir)
        self.metadata_root = Path(metadata_root)
        self.git_dir = self.metadata_root / self.workspace_dir.name
        self.hooks_dir = self.metadata_root / ".empty-hooks"
        self.lock = FileLock(str(self.git_dir / "harness.lock"))
        self.replay = JsonLedger(self.git_dir / "replay.json")
        self._ledger_path = self.git_dir / "checkpoints.jsonl"

    # ------------------------------------------------------------------ git
    def _git_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update(
            {
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_OPTIONAL_LOCKS": "0",
            }
        )
        return env

    def _git_command(self, args: tuple[str, ...], cwd: Path | None) -> list[str]:
        command = ["git"]
        if cwd is not None:
            command.extend(["-C", str(cwd)])
        command.extend(
            [
                "-c",
                f"core.hooksPath={self.hooks_dir.as_posix()}",
                "-c",
                "core.fsmonitor=false",
                "-c",
                f"core.attributesFile={os.devnull}",
            ]
        )
        if cwd is None:
            command.extend(
                [f"--git-dir={self.git_dir}", f"--work-tree={self.workspace_dir}"]
            )
        command.extend(args)
        return command

    def git(
        self,
        *args: str,
        check: bool = True,
        cwd: Path | None = None,
        error_code: str = "checkpoint_failed",
    ) -> subprocess.CompletedProcess[str]:
        """Run hardened Git against the shadow repo or a linked worktree."""
        completed = subprocess.run(
            self._git_command(args, cwd),
            check=False,
            capture_output=True,
            text=True,
            env=self._git_env(),
        )
        if check and completed.returncode != 0:
            stderr = (completed.stderr or completed.stdout or "").strip()
            raise HarnessError(
                error_code,
                f"git {' '.join(args)} failed with exit {completed.returncode}: {stderr}",
                detail={"exit_code": completed.returncode, "stderr": stderr},
            )
        return completed

    def _git(
        self, *args: str, check: bool = True, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.git(*args, check=check, cwd=cwd)

    def _prepare_metadata(self) -> None:
        self.workspace_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.metadata_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.hooks_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.git_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        for path in (self.metadata_root, self.hooks_dir, self.git_dir):
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass

    def init(self) -> str:
        self._prepare_metadata()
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

    # ------------------------------------------------------- checkpoint ledger
    def _ledger_records(self) -> list[dict[str, Any]]:
        try:
            lines = self._ledger_path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        records: list[dict[str, Any]] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict) and record.get("step_id") and record.get("commit_hash"):
                records.append(record)
        return records

    def _ledger_first(self) -> dict[str, dict[str, Any]]:
        first: dict[str, dict[str, Any]] = {}
        for record in self._ledger_records():
            first.setdefault(str(record["step_id"]), record)
        return first

    def _ledger_last(self) -> dict[str, dict[str, Any]]:
        """Latest record per step id; a rewind may create a new generation."""
        last: dict[str, dict[str, Any]] = {}
        for record in self._ledger_records():
            last[str(record["step_id"])] = record
        return last

    def _append_ledger(self, checkpoint: Checkpoint) -> None:
        record = {
            "step_id": checkpoint.step_id,
            "commit_hash": checkpoint.commit_hash,
            "parent_hash": checkpoint.parent_hash,
            "noop": checkpoint.noop,
            "metadata": checkpoint.metadata,
            "created_at": checkpoint.created_at.isoformat(),
        }
        self._ledger_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        descriptor = os.open(
            self._ledger_path,
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            0o600,
        )
        try:
            os.write(descriptor, line.encode("utf-8"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    def _checkpoint_from_record(record: dict[str, Any], *, noop: bool) -> Checkpoint:
        created_at = record.get("created_at")
        try:
            parsed = datetime.fromisoformat(created_at) if created_at else datetime.now(timezone.utc)
        except ValueError:
            parsed = datetime.now(timezone.utc)
        return Checkpoint(
            step_id=str(record["step_id"]),
            commit_hash=str(record["commit_hash"]),
            parent_hash=record.get("parent_hash"),
            noop=noop,
            files_changed=0,
            insertions=0,
            deletions=0,
            created_at=parsed,
            metadata=record.get("metadata") or {},
        )

    def create_checkpoint(self, step_id: str, metadata: dict | None = None) -> Checkpoint:
        with self.lock:
            existing = self._ledger_last().get(step_id)
            if existing is not None:
                commit = str(existing["commit_hash"])
                # A duplicate step normally reuses its first checkpoint.  After
                # a REWIND, however, that commit lives on a discarded branch and
                # is not an ancestor of the restored HEAD; a re-execution must
                # capture the new tree instead of restoring the old branch.
                ancestor = self._git(
                    "merge-base",
                    "--is-ancestor",
                    commit,
                    self.current_head(),
                    check=False,
                )
                if ancestor.returncode == 0:
                    return self._checkpoint_from_record(existing, noop=True)

            self._git("add", "-A")
            diff = self._git("diff", "--cached", "--quiet", check=False)
            if diff.returncode > 1:
                raise HarnessError(
                    "checkpoint_failed",
                    f"git diff 失败: {diff.stderr.strip()}",
                    detail={"stderr": diff.stderr},
                )
            if diff.returncode == 0:
                checkpoint = Checkpoint(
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
                self._append_ledger(checkpoint)
                return checkpoint
            parent = self.current_head()
            self._git("commit", "-m", f"checkpoint:{step_id}")
            commit = self.current_head()
            checkpoint = Checkpoint(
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
            self._append_ledger(checkpoint)
            return checkpoint

    def create_checkpoint_hash(self, step_id: str, metadata: dict | None = None) -> str:
        return self.create_checkpoint(step_id, metadata).commit_hash

    def resolve_commit(self, ref: str) -> str:
        """Public read-only commit resolution used by the branch protocol."""
        return self._resolve_commit(ref)

    # -------------------------------------------------------------- branches
    def has_checkpoint(self, step_id: str) -> bool:
        """Return whether ``step_id`` has a resolvable checkpoint commit."""
        with self.lock:
            record = self._ledger_first().get(step_id)
            if record is not None:
                return True
            return any(
                checkpoint.step_id == step_id
                for checkpoint in self._list_checkpoints_locked()
            )

    def create_branch(self, name: str, commit: str) -> str:
        """Create (or force-update) ``name`` at ``commit`` in the shadow repo.

        The branch points at the checkpoint commit, so the old branch history
        is preserved for later comparison.  Invalid refs and unknown commits
        raise ``HarnessError`` instead of silently creating a wrong branch.
        """
        if not name or not commit:
            raise HarnessError(
                "branch_failed", "branch name and commit are required"
            )
        checked = self._git("check-ref-format", "--branch", name, check=False)
        if checked.returncode != 0:
            raise HarnessError(
                "branch_failed",
                f"invalid branch name: {name}",
                detail={"stderr": checked.stderr.strip()},
            )
        resolved = self._resolve_commit(commit)
        with self.lock:
            self._git("branch", "--force", name, resolved)
        return resolved

    def resolve_step_commit(self, step_id: str) -> str:
        """Read-only lookup of the latest commit recorded for ``step_id``."""
        with self.lock:
            record = self._ledger_last().get(step_id)
            if record is not None:
                return str(record["commit_hash"])
            for checkpoint in self._list_checkpoints_locked():
                if checkpoint.step_id == step_id:
                    return checkpoint.commit_hash
        raise HarnessError("checkpoint_not_found", f"step {step_id} not found")

    # ------------------------------------------------------------------ diff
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
            record = self._ledger_first().get(step_id)
            if record is not None:
                self._rollback_locked(str(record["commit_hash"]))
                return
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
        ledger = self._ledger_first()
        log = self._git("log", "--format=%H%x00%P%x00%s").stdout.splitlines()
        result: list[Checkpoint] = []
        seen_steps: set[str] = set()
        for line in log:
            commit, parents, subject = line.split("\x00")
            if not subject.startswith("checkpoint:"):
                continue
            step_id = subject.split(":", 1)[1]
            if step_id in seen_steps:
                continue
            record = ledger.get(step_id)
            if record is not None:
                if str(record["commit_hash"]) != commit:
                    continue
                result.append(self._checkpoint_from_record(record, noop=bool(record.get("noop"))))
            else:
                result.append(
                    Checkpoint(
                        step_id=step_id,
                        commit_hash=commit,
                        parent_hash=parents.split()[0] if parents else None,
                        noop=False,
                        files_changed=0,
                        insertions=0,
                        deletions=0,
                        created_at=datetime.now(timezone.utc),
                    )
                )
            seen_steps.add(step_id)
        return result

    # --------------------------------------------------------- replay ledger
    def replay_get(self, namespace: str, key: tuple[str, ...]) -> dict[str, Any] | None:
        value = self.replay.get((namespace, *key))
        return value if isinstance(value, dict) else None

    def replay_put(self, namespace: str, key: tuple[str, ...], value: dict[str, Any]) -> None:
        self.replay.put((namespace, *key), value)
