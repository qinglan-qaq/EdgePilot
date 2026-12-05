from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class HarnessError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False, detail: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.detail = detail or {}


class ResourceLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cpu_quota: int | None = Field(default=None, ge=1_000)
    cpu_period: int = Field(default=100_000, ge=1_000)
    nano_cpus: int | None = Field(default=None, ge=100_000_000)
    mem_limit: str = "2g"
    memswap_limit: str = "2g"
    pids_limit: int = Field(default=256, ge=1)
    disk_quota_mb: int | None = Field(default=10_240, ge=1)
    nofile: int = Field(default=4096, ge=64)

    @model_validator(mode="after")
    def _cpu_mode(self) -> "ResourceLimits":
        if self.cpu_quota is None and self.nano_cpus is None:
            self.cpu_quota = 200_000
        if self.cpu_quota is not None and self.nano_cpus is not None:
            raise ValueError("cpu_quota 与 nano_cpus 只能设置一个")
        return self


class NetworkPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["none", "allowlist_proxy"] = "none"
    proxy_url: str | None = None
    allowed_domains: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _proxy_required(self) -> "NetworkPolicy":
        if self.mode == "allowlist_proxy" and not self.proxy_url:
            raise ValueError("allowlist_proxy 模式必须提供 proxy_url")
        return self


class SandboxSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    image: str = "omniharness/workspace:local"
    workdir: str = ""
    workspaces_root: str = "/data/workspaces"
    volume_name: str = "workspace_data"
    limits: ResourceLimits = Field(default_factory=ResourceLimits)
    network: NetworkPolicy = Field(default_factory=NetworkPolicy)
    network_disabled: bool = True
    env: dict[str, str] = Field(default_factory=dict)
    ttl_sec: int = Field(default=3600, ge=60)
    labels: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _workspace_paths(self) -> "SandboxSpec":
        def _posix(path: str) -> str:
            return path.replace("\\", "/")

        base = _posix(self.workspaces_root).rstrip("/")
        root = f"{base}/{self.workspace_id}"
        worktrees_root = f"{base}/.harness_worktrees/{self.workspace_id}"
        if not self.workdir:
            self.workdir = root
        self.workdir = _posix(self.workdir)
        workdir = self.workdir
        if "/../" in f"{workdir}/" or workdir.startswith("/../"):
            raise ValueError("workdir 不能包含 ..")
        allowed = (root, worktrees_root)
        if not any(workdir == r or workdir.startswith(r + "/") for r in allowed):
            raise ValueError("workdir 必须位于主工作区或 worktree 根内")
        if not self.volume_name:
            raise ValueError("volume_name 不能为空")
        return self

    @model_validator(mode="after")
    def _network_mode(self) -> "SandboxSpec":
        if self.network_disabled and self.network.mode != "none":
            raise ValueError("network_disabled=true 时 network.mode 必须为 none")
        if not self.network_disabled and self.network.mode == "none":
            raise ValueError("network_disabled=false 时必须配置 allowlist_proxy")
        return self


class SandboxInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sandbox_id: str
    container_id: str
    workspace_id: str
    volume_name: str
    workdir: str
    status: Literal["created", "running", "stopped", "removed", "error"]
    created_at: datetime
    last_used_at: datetime


class ExecResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool
    truncated: bool = False
    detail: dict = Field(default_factory=dict)


class ReclaimReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scanned: int
    removed: list[str]
    errors: list[dict]


class FileBatchResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    applied: int
    revision: int
    failed: list[dict] = Field(default_factory=list)
    conflicts: list[dict] = Field(default_factory=list)
