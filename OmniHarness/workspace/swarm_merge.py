from __future__ import annotations

import asyncio
import os
import re
import shutil
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .models import ExecResult, HarnessError, SandboxSpec
from .paths import assert_real_directory
from .sandbox import SandboxManager
from .snapshot import WorkspaceSnapshotter

_AGENT_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_AGENT_BRANCH_PREFIX = "agent/"
_CONFLICT_BLOCK_LIMIT = 16 * 1024
_VERIFY_OUTPUT_LIMIT = 64 * 1024
_REPLAY_NAMESPACE = "merge"


class AgentWorkspace(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str
    branch: str
    worktree_path: str
    base_hash: str
    head_hash: str | None = None


class MergeResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str
    status: Literal["merged", "conflict", "verification_failed", "error", "noop"]
    branch: str
    target_branch: str
    pre_merge_hash: str
    merge_commit: str | None = None
    conflict_files: list[str] = Field(default_factory=list)
    conflict_blocks: dict[str, str] = Field(default_factory=dict)
    verify_exit_code: int | None = None
    verify_stdout: str = ""
    verify_stderr: str = ""
    rolled_back: bool = False
    message: str = ""


class SwarmWorkspaceCoordinator:
    def __init__(
        self,
        snapshotter: WorkspaceSnapshotter,
        workspace_dir: Path,
        *,
        workspaces_root: Path = Path("/data/workspaces"),
        target_branch: str = "main",
        sandbox_manager: SandboxManager | None = None,
        sandbox_spec: SandboxSpec | None = None,
    ) -> None:
        self.snapshotter = snapshotter
        self.workspace_dir = Path(workspace_dir)
        self.workspaces_root = Path(workspaces_root)
        self.target_branch = target_branch
        self.sandbox_manager = sandbox_manager
        self.sandbox_spec = sandbox_spec
        self.worktrees_root = self.workspaces_root / ".harness_worktrees" / self.workspace_dir.name
        self._base_hashes: dict[str, str] = {}
        root_real = Path(os.path.realpath(self.workspaces_root))
        expected = root_real / self.workspace_dir.name
        if Path(os.path.realpath(self.workspace_dir)) != expected:
            raise HarnessError(
                "path_escape",
                f"workspace_dir {self.workspace_dir} must be {self.workspaces_root}/{self.workspace_dir.name}",
            )
        assert_real_directory(root_real, self.workspace_dir)

    def _git(self, *args: str, check: bool = True, cwd: Path | None = None):
        return self.snapshotter.git(*args, check=check, cwd=cwd, error_code="merge_failed")

    def _validate_agent_id(self, agent_id: str) -> None:
        if not _AGENT_ID_RE.match(agent_id):
            raise HarnessError("invalid_agent_id", f"invalid agent id: {agent_id!r}")

    def _branch(self, agent_id: str) -> str:
        return f"{_AGENT_BRANCH_PREFIX}{agent_id}"

    def _worktree_path(self, agent_id: str) -> Path:
        return self.worktrees_root / f"agent-{agent_id}"

    def _replay_key(self, agent_id: str, head_hash: str) -> tuple[str, ...]:
        return (self.workspace_dir.name, agent_id, head_hash)

    def _replay(self, agent_id: str, head_hash: str) -> MergeResult | None:
        stored = self.snapshotter.replay_get(_REPLAY_NAMESPACE, self._replay_key(agent_id, head_hash))
        if stored is None:
            return None
        try:
            return MergeResult.model_validate(stored)
        except Exception:
            return None

    def _remember(self, result: MergeResult, head_hash: str) -> MergeResult:
        self.snapshotter.replay_put(
            _REPLAY_NAMESPACE,
            self._replay_key(result.agent_id, head_hash),
            result.model_dump(mode="json"),
        )
        return result

    def create_agent_workspace(self, agent_id: str, base_branch: str | None = None) -> AgentWorkspace:
        self._validate_agent_id(agent_id)
        with self.snapshotter.lock:
            base = (
                self.snapshotter.current_head()
                if base_branch is None
                else self.snapshotter._resolve_commit(base_branch)
            )
            branch = self._branch(agent_id)
            path = self._worktree_path(agent_id)
            if self._git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0:
                raise HarnessError("branch_exists", f"branch {branch} already exists")
            if path.exists():
                raise HarnessError("worktree_exists", f"worktree {path} already exists")
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o770)
            try:
                os.chmod(path.parent, 0o770)
            except OSError:
                pass
            self._git("worktree", "add", "-b", branch, str(path), base)
            self._base_hashes[agent_id] = base
            return AgentWorkspace(
                agent_id=agent_id,
                branch=branch,
                worktree_path=str(path),
                base_hash=base,
            )

    def list_agent_workspaces(self) -> list[AgentWorkspace]:
        raw = self._git("worktree", "list", "--porcelain").stdout
        root = self.worktrees_root.resolve()
        result: list[AgentWorkspace] = []
        for block in raw.split("\n\n"):
            worktree_path: str | None = None
            head_hash: str | None = None
            branch_ref: str | None = None
            for line in block.splitlines():
                if line.startswith("worktree "):
                    worktree_path = line[len("worktree ") :]
                elif line.startswith("HEAD "):
                    head_hash = line[len("HEAD ") :]
                elif line.startswith("branch "):
                    branch_ref = line[len("branch ") :]
            if not worktree_path or not branch_ref:
                continue
            if not branch_ref.startswith(f"refs/heads/{_AGENT_BRANCH_PREFIX}"):
                continue
            agent_id = branch_ref[len(f"refs/heads/{_AGENT_BRANCH_PREFIX}") :]
            if not _AGENT_ID_RE.match(agent_id):
                continue
            path = Path(worktree_path)
            try:
                path.resolve().relative_to(root)
            except (OSError, ValueError):
                continue
            if path.name != f"agent-{agent_id}" or not path.exists():
                continue
            result.append(
                AgentWorkspace(
                    agent_id=agent_id,
                    branch=f"{_AGENT_BRANCH_PREFIX}{agent_id}",
                    worktree_path=str(path),
                    base_hash=self._base_hashes.get(agent_id, ""),
                    head_hash=head_hash,
                )
            )
        result.sort(key=lambda workspace: workspace.agent_id)
        return result

    def _assert_worktree_binding(self, path: Path) -> None:
        probe = self._git("rev-parse", "--git-common-dir", cwd=path, check=False)
        if probe.returncode != 0 or not probe.stdout.strip():
            raise HarnessError(
                "path_escape",
                f"cannot resolve git common dir for worktree {path}: {probe.stderr.strip()}",
            )
        common = Path(probe.stdout.strip())
        if not common.is_absolute():
            common = path / common
        if common.resolve() != self.snapshotter.git_dir.resolve():
            raise HarnessError(
                "path_escape",
                f"worktree {path} is not bound to {self.snapshotter.git_dir}",
            )

    def _commit_agent_worktree(self, agent_id: str, path: Path) -> None:
        if not path.is_dir():
            return
        self._assert_worktree_binding(path)
        self._git("add", "-A", cwd=path)
        diff = self._git("diff", "--cached", "--quiet", cwd=path, check=False)
        if diff.returncode == 0:
            return
        if diff.returncode > 1:
            raise HarnessError(
                "merge_failed",
                f"git diff failed in worktree: {diff.stderr.strip()}",
                detail={"stderr": diff.stderr},
            )
        self._git("commit", "-m", f"agent:{agent_id}: checkpoint", cwd=path)

    def _read_conflict_block(self, name: str, limit: int) -> str:
        if limit <= 0:
            return ""
        candidate = (self.workspace_dir / name).resolve()
        try:
            candidate.relative_to(self.workspace_dir.resolve())
        except (OSError, ValueError):
            return ""
        try:
            data = candidate.read_bytes()[:limit]
        except OSError:
            return ""
        return data.decode("utf-8", errors="replace")[:limit]

    def _verification_spec(self) -> SandboxSpec:
        base = self.sandbox_spec
        if base is None:
            base = SandboxSpec(
                workspace_id=self.workspace_dir.name,
                workdir=str(self.workspace_dir),
                workspaces_root=str(self.workspaces_root),
            )
        raw = base.model_dump(mode="python")
        raw.update(
            {
                "workspace_id": self.workspace_dir.name,
                "workdir": str(self.workspace_dir),
                "workspaces_root": str(self.workspaces_root),
                "env": {**base.env, "CI": "true", "HARNESS_VERIFY": "1"},
            }
        )
        return SandboxSpec.model_validate(raw)

    async def _verify_in_sandbox(self, verify_cmd: str, verify_timeout_sec: float) -> ExecResult:
        assert self.sandbox_manager is not None
        spec = self._verification_spec()
        sandbox = await self.sandbox_manager.create(spec)
        try:
            sandbox = await self.sandbox_manager.start(sandbox.sandbox_id)
            return await self.sandbox_manager.exec_command(
                sandbox.sandbox_id,
                verify_cmd,
                timeout_sec=verify_timeout_sec,
                cwd=str(self.workspace_dir),
                env={"CI": "true", "HARNESS_VERIFY": "1"},
            )
        finally:
            await self.sandbox_manager.stop(sandbox.sandbox_id)

    def _verification_failed(
        self,
        agent_id: str,
        branch: str,
        pre: str,
        result: ExecResult,
        message: str = "",
    ) -> MergeResult:
        return MergeResult(
            agent_id=agent_id,
            status="verification_failed",
            branch=branch,
            target_branch=self.target_branch,
            pre_merge_hash=pre,
            verify_exit_code=result.exit_code,
            verify_stdout=result.stdout[:_VERIFY_OUTPUT_LIMIT],
            verify_stderr=result.stderr[:_VERIFY_OUTPUT_LIMIT],
            rolled_back=True,
            message=message,
        )

    def merge_agent_branch(
        self,
        agent_id: str,
        verify_cmd: str | None = None,
        *,
        verify_timeout_sec: float = 120.0,
    ) -> MergeResult:
        self._validate_agent_id(agent_id)

        branch = self._branch(agent_id)
        path = self._worktree_path(agent_id)
        with self.snapshotter.lock:
            self._commit_agent_worktree(agent_id, path)
            head = self._git(
                "rev-parse", "--verify", "--quiet", "--end-of-options", f"{branch}^{{commit}}", check=False
            )
            if head.returncode != 0:
                raise HarnessError("branch_not_found", f"branch {branch} not found")
            head_hash = head.stdout.strip()
            replayed = self._replay(agent_id, head_hash)
            if replayed is not None:
                return replayed
            pre = self.snapshotter.current_head()

            if head_hash == pre:
                return self._remember(
                    MergeResult(
                        agent_id=agent_id,
                        status="noop",
                        branch=branch,
                        target_branch=self.target_branch,
                        pre_merge_hash=pre,
                        merge_commit=pre,
                    ),
                    head_hash,
                )

            if verify_cmd and self.sandbox_manager is None:
                return self._remember(
                    MergeResult(
                        agent_id=agent_id,
                        status="error",
                        branch=branch,
                        target_branch=self.target_branch,
                        pre_merge_hash=pre,
                        message="sandbox_required",
                        rolled_back=True,
                    ),
                    head_hash,
                )

            merge = self._git("merge", "--no-ff", branch, "-m", f"merge:{agent_id}", check=False)
            if merge.returncode != 0:
                conflicts = self._git("diff", "--name-only", "--diff-filter=U").stdout.splitlines()
                if conflicts:
                    blocks: dict[str, str] = {}
                    for name in conflicts:
                        blocks[name] = self._read_conflict_block(name, _CONFLICT_BLOCK_LIMIT)
                    self._git("merge", "--abort", check=False)
                    self._git("reset", "--hard", pre)
                    return self._remember(
                        MergeResult(
                            agent_id=agent_id,
                            status="conflict",
                            branch=branch,
                            target_branch=self.target_branch,
                            pre_merge_hash=pre,
                            conflict_files=conflicts,
                            conflict_blocks=blocks,
                            rolled_back=True,
                            message=f"merge conflict in {len(conflicts)} file(s)",
                        ),
                        head_hash,
                    )
                self._git("merge", "--abort", check=False)
                self._git("reset", "--hard", pre)
                return self._remember(
                    MergeResult(
                        agent_id=agent_id,
                        status="error",
                        branch=branch,
                        target_branch=self.target_branch,
                        pre_merge_hash=pre,
                        message=(merge.stderr or merge.stdout).strip(),
                        rolled_back=True,
                    ),
                    head_hash,
                )

            commit = self.snapshotter.current_head()
            if commit == pre:
                return self._remember(
                    MergeResult(
                        agent_id=agent_id,
                        status="noop",
                        branch=branch,
                        target_branch=self.target_branch,
                        pre_merge_hash=pre,
                        merge_commit=pre,
                    ),
                    head_hash,
                )

            if verify_cmd:
                try:
                    verification = asyncio.run(
                        self._verify_in_sandbox(verify_cmd, verify_timeout_sec)
                    )
                except Exception as exc:
                    self._git("reset", "--hard", pre)
                    return self._remember(
                        MergeResult(
                            agent_id=agent_id,
                            status="error",
                            branch=branch,
                            target_branch=self.target_branch,
                            pre_merge_hash=pre,
                            message=f"verification_error: {exc}",
                            rolled_back=True,
                        ),
                        head_hash,
                    )
                if verification.exit_code != 0:
                    self._git("reset", "--hard", pre)
                    return self._remember(
                        self._verification_failed(
                            agent_id,
                            branch,
                            pre,
                            verification,
                            message=f"verification command exited {verification.exit_code}",
                        ),
                        head_hash,
                    )

            return self._remember(
                MergeResult(
                    agent_id=agent_id,
                    status="merged",
                    branch=branch,
                    target_branch=self.target_branch,
                    pre_merge_hash=pre,
                    merge_commit=commit,
                ),
                head_hash,
            )

    def cleanup_agent_workspace(self, agent_id: str) -> None:
        self._validate_agent_id(agent_id)
        path = self._worktree_path(agent_id)
        branch = self._branch(agent_id)
        with self.snapshotter.lock:
            if path.exists():
                self._git("worktree", "remove", "--force", str(path), check=False)
            self._git("worktree", "prune", check=False)
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
                self._git("worktree", "prune", check=False)
            self._git("branch", "-D", branch, check=False)
            self._base_hashes.pop(agent_id, None)
