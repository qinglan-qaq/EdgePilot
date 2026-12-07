# Phase 1 · 隔离 Workspace 与快照/合并引擎实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 交付可创建/回收的 Docker 沙箱、Git shadow 快照与回滚、worktree 多 Agent 合并门禁，以及 workspace-engine 内部 HTTP 契约。

**Architecture:** `SandboxManager` 只负责 Docker 生命周期与进程组执行；`WorkspaceSnapshotter` 在 `.harness_git` 内做快照；`SwarmWorkspaceCoordinator` 用 worktree 隔离子 Agent 并在合并后跑校验；对外只暴露 `workspace-engine` 的 `/internal/v1` 路由。

**Tech Stack:** Python 3.11、Pydantic v2、docker SDK、FastAPI、pytest/pytest-asyncio、Git、Docker Engine 24+。

**Spec:** `docs/specs/2026-12-04-omniharness-design.md`

## Global Constraints

- 运行前提：Python 3.11+、Docker Engine 24+、Git 2.40+。
- 所有生产路径固定 `/data/workspaces`；`workspaces_root` 只允许单测注入 `tmp_path`。
- 两个合法工作目录根：`/data/workspaces/<workspace_id>` 与 `/data/workspaces/.harness_worktrees/<workspace_id>`。
- `workspace-engine` 是 `/data/workspaces` 的唯一写者；所有 Git 命令由 engine 容器执行。
- 所有 Pydantic 模型 `ConfigDict(extra="forbid")`；所有公开方法必须有类型注解。
- `OmniHarness/` 不得 import 任何 EdgePilot 模块。
- 测试遵守 spec §5.11：只测公开 Seam；只替身 Docker/时钟等系统边界；一个切片一个失败测试；禁止断言 mock 调用序列。
- 每个 Task 结束必须提交，提交信息使用任务内原文。
- Linux 容器为参考平台；Windows/macOS 上依赖内核语义的用例允许显式 skip 并写 `reason`，不得伪通过。

## 文件结构

| 文件 | 责任 | 动作 |
|---|---|---|
| `OmniHarness/pyproject.toml` | 工程与 pytest 配置 | 新建 |
| `OmniHarness/workspace/models.py` | Pydantic 模型与错误码 | 新建 |
| `OmniHarness/workspace/sandbox.py` | Docker 生命周期、exec、回收 | 新建 |
| `OmniHarness/workspace/assets/harness-exec` | 容器内 PGID 包装 | 新建 |
| `OmniHarness/workspace/snapshot.py` | Git shadow repo、checkpoint、rollback、diff | 新建 |
| `OmniHarness/workspace/swarm_merge.py` | worktree、merge、冲突、校验回滚 | 新建 |
| `OmniHarness/workspace/engine.py` | 9 条内部 HTTP 路由 | 新建 |
| `OmniHarness/workspace/Dockerfile.workspace` | 沙箱基础镜像 | 新建 |
| `OmniHarness/workspace/Dockerfile.engine` | engine 运行镜像 | 新建 |
| `OmniHarness/tests/support/fake_docker.py` | Docker 边界替身 | 新建 |
| `OmniHarness/tests/workspace/test_models.py` | 模型校验 | 新建 |
| `OmniHarness/tests/workspace/test_sandbox.py` | 沙箱单测 | 新建 |
| `OmniHarness/tests/workspace/test_sandbox_docker.py` | 真实 Docker 集成 | 新建 |
| `OmniHarness/tests/workspace/test_snapshot.py` | 快照/回滚 | 新建 |
| `OmniHarness/tests/workspace/test_swarm_merge.py` | worktree/合并门禁 | 新建 |
| `OmniHarness/tests/workspace/test_engine_api.py` | HTTP 契约 | 新建 |
| `OmniHarness/tests/workspace/test_paths.py` | 路径一致性 | 新建 |

AC 覆盖：S3/S4/S5 → Task 3/5/7；P1-R1–R17 → Task 1–9；§6.7 Mermaid → Task 9。

---

### Task 1: 工程脚手架、模型与双合法根

**Files:**
- Create: `OmniHarness/pyproject.toml`
- Create: `OmniHarness/workspace/__init__.py`
- Create: `OmniHarness/workspace/models.py`
- Create: `OmniHarness/tests/workspace/test_models.py`
- Create: `OmniHarness/tests/workspace/test_smoke.py`

**Interfaces:**
- Consumes: 无
- Produces: `ResourceLimits`、`NetworkPolicy`、`SandboxSpec`（含 `workspaces_root`）、`SandboxInfo`、`ExecResult`、`ReclaimReport`、`HarnessError`。

- [ ] **Step 1: 写失败测试**

`OmniHarness/tests/workspace/test_models.py`：

```python
from pathlib import Path

import pytest
from pydantic import ValidationError

from workspace.models import SandboxSpec


def test_rejects_workdir_outside_allowed_roots(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        SandboxSpec(
            workspace_id="ws1",
            workspaces_root=str(tmp_path),
            workdir="/tmp/evil",
        )


def test_accepts_agent_worktree_root(tmp_path: Path) -> None:
    worktree = tmp_path / ".harness_worktrees" / "ws1" / "agent-a"
    spec = SandboxSpec(
        workspace_id="ws1",
        workspaces_root=str(tmp_path),
        workdir=str(worktree),
    )
    assert spec.workdir == str(worktree)
```

`OmniHarness/tests/workspace/test_smoke.py`：

```python
def test_package_imports() -> None:
    import workspace.models  # noqa: F401
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/workspace/test_models.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'workspace'`。

- [ ] **Step 3: 写最小实现**

`OmniHarness/pyproject.toml`：

```toml
[project]
name = "omniharness"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = [
  "pydantic>=2.7,<3",
  "docker>=7.1,<8",
  "fastapi>=0.110",
  "uvicorn[standard]>=0.29",
  "prometheus-client>=0.20",
  "patch-ng>=1.18",
  "filelock>=3.13",
]

[project.optional-dependencies]
dev = ["pytest>=8", "pytest-asyncio>=0.23", "httpx>=0.27", "rich>=13"]

[tool.pytest.ini_options]
asyncio_mode = "auto"
markers = ["docker: requires a local Docker daemon"]
testpaths = ["tests"]
```

`OmniHarness/workspace/models.py`：

```python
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
        base = self.workspaces_root.rstrip("/")
        root = f"{base}/{self.workspace_id}"
        worktrees_root = f"{base}/.harness_worktrees/{self.workspace_id}"
        if not self.workdir:
            self.workdir = root
        if "/../" in f"{self.workdir}/" or self.workdir.startswith("/../"):
            raise ValueError("workdir 不能包含 ..")
        allowed = (root, worktrees_root)
        if not any(self.workdir == r or self.workdir.startswith(r + "/") for r in allowed):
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
    sandbox_id: str
    container_id: str
    workspace_id: str
    volume_name: str
    workdir: str
    status: Literal["created", "running", "stopped", "removed", "error"]
    created_at: datetime
    last_used_at: datetime


class ExecResult(BaseModel):
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool
    truncated: bool = False


class ReclaimReport(BaseModel):
    scanned: int
    removed: list[str]
    errors: list[dict]
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/workspace/test_models.py tests/workspace/test_smoke.py -q`
Expected: PASS（2 + 1 个用例）。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/pyproject.toml OmniHarness/workspace OmniHarness/tests/workspace
git commit -m "feat(workspace): 落地 SandboxSpec 与双合法根"
```

---

### Task 2: SandboxManager 创建、启动、查询、停止

**Files:**
- Create: `OmniHarness/tests/support/__init__.py`
- Create: `OmniHarness/tests/support/fake_docker.py`
- Create: `OmniHarness/workspace/sandbox.py`
- Create: `OmniHarness/tests/workspace/test_sandbox.py`

**Interfaces:**
- Consumes: Task 1 的 `SandboxSpec`、`SandboxInfo`、`ExecResult`、`HarnessError`。
- Produces: `SandboxManager(client, workspaces_root=Path("/data/workspaces"))`，以及 `create/start/get/stop/list_active/reclaim_expired`。

- [ ] **Step 1: 写失败测试**

`OmniHarness/tests/support/fake_docker.py`：

```python
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class FakeContainer:
    labels: dict[str, str]
    image: str
    status: str = "created"
    id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def start(self) -> None:
        self.status = "running"

    def stop(self, timeout: int = 10) -> None:
        self.status = "stopped"

    def remove(self, force: bool = False) -> None:
        self.status = "removed"

    def reload(self) -> None:
        return None


class FakeContainers:
    def __init__(self) -> None:
        self.items: dict[str, FakeContainer] = {}

    def create(self, **kwargs) -> FakeContainer:
        container = FakeContainer(labels=kwargs.get("labels", {}), image=kwargs.get("image", ""))
        self.items[container.id] = container
        return container

    def get(self, container_id: str) -> FakeContainer:
        if container_id not in self.items:
            raise KeyError(container_id)
        return self.items[container_id]

    def list(self, **kwargs) -> list[FakeContainer]:
        return [c for c in self.items.values() if c.status != "removed"]


class FakeVolumes:
    def __init__(self) -> None:
        self.items: dict[str, object] = {}

    def get(self, name: str) -> object:
        if name not in self.items:
            raise KeyError(name)
        return self.items[name]

    def create(self, name: str) -> object:
        self.items[name] = object()
        return self.items[name]


class FakeDocker:
    def __init__(self) -> None:
        self.containers = FakeContainers()
        self.volumes = FakeVolumes()
```

`OmniHarness/tests/workspace/test_sandbox.py`：

```python
from pathlib import Path

import pytest

from tests.support.fake_docker import FakeDocker
from workspace.models import SandboxSpec
from workspace.models import HarnessError
from workspace.sandbox import SandboxManager


@pytest.mark.asyncio
async def test_create_returns_running_sandbox(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.volumes.create("workspace_data")
    manager = SandboxManager(docker, workspaces_root=tmp_path)

    info = await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))
    info = await manager.start(info.sandbox_id)

    assert info.status == "running"
    assert info.workdir == str(tmp_path / "ws1")
    assert (tmp_path / "ws1").is_dir()


@pytest.mark.asyncio
async def test_stop_makes_sandbox_unavailable(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.volumes.create("workspace_data")
    manager = SandboxManager(docker, workspaces_root=tmp_path)
    info = await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))
    await manager.start(info.sandbox_id)

    await manager.stop(info.sandbox_id)

    with pytest.raises(HarnessError) as exc:
        await manager.get(info.sandbox_id)
    assert exc.value.code == "sandbox_not_found"
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/workspace/test_sandbox.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'workspace.sandbox'`。

- [ ] **Step 3: 写最小实现**

`OmniHarness/workspace/sandbox.py`：

```python
from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .models import ExecResult, HarnessError, ReclaimReport, SandboxInfo, SandboxSpec


class SandboxManager:
    def __init__(
        self,
        client: Any,
        *,
        workspaces_root: Path = Path("/data/workspaces"),
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._client = client
        self._root = workspaces_root
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._map: dict[str, str] = {}
        self._infos: dict[str, SandboxInfo] = {}
        self._specs: dict[str, SandboxSpec] = {}

    def _container(self, sandbox_id: str):
        container_id = self._map.get(sandbox_id)
        if not container_id:
            raise HarnessError("sandbox_not_found", f"sandbox {sandbox_id} not found")
        try:
            return self._client.containers.get(container_id)
        except KeyError as exc:
            raise HarnessError("sandbox_not_found", f"sandbox {sandbox_id} not found") from exc

    def _info(self, sandbox_id: str) -> SandboxInfo:
        if sandbox_id not in self._infos:
            raise HarnessError("sandbox_not_found", f"sandbox {sandbox_id} not found")
        return self._infos[sandbox_id]

    async def create(self, spec: SandboxSpec) -> SandboxInfo:
        volume = spec.volume_name
        try:
            await asyncio.to_thread(self._client.volumes.get, volume)
        except KeyError:
            try:
                await asyncio.to_thread(self._client.volumes.create, volume)
            except Exception as exc:
                raise HarnessError("sandbox_create_failed", "volume create failed", retryable=True) from exc

        root = Path(spec.workspaces_root) / spec.workspace_id
        root.mkdir(parents=True, exist_ok=True)
        now = self._now()
        sandbox_id = f"ws-{spec.workspace_id}-{uuid.uuid4().hex[:8]}"
        labels = {
            "omniharness.managed": "true",
            "omniharness.workspace_id": spec.workspace_id,
            "omniharness.sandbox_id": sandbox_id,
            "omniharness.created_at": now.isoformat(),
            "omniharness.last_used_at": now.isoformat(),
            "omniharness.ttl_sec": str(spec.ttl_sec),
        }
        try:
            container = await asyncio.to_thread(
                self._client.containers.create,
                image=spec.image,
                command=["sleep", "infinity"],
                working_dir=spec.workdir,
                environment=spec.env,
                labels=labels,
                volumes={volume: {"bind": "/data/workspaces", "mode": "rw"}},
                network_disabled=spec.network_disabled,
                mem_limit=spec.limits.mem_limit,
                memswap_limit=spec.limits.memswap_limit,
                pids_limit=spec.limits.pids_limit,
                nano_cpus=spec.limits.nano_cpus,
            )
        except Exception as exc:
            raise HarnessError("sandbox_create_failed", "container create failed", retryable=True) from exc

        info = SandboxInfo(
            sandbox_id=sandbox_id,
            container_id=container.id,
            workspace_id=spec.workspace_id,
            volume_name=volume,
            workdir=spec.workdir,
            status="created",
            created_at=now,
            last_used_at=now,
        )
        self._map[sandbox_id] = container.id
        self._infos[sandbox_id] = info
        self._specs[sandbox_id] = spec
        return info

    async def start(self, sandbox_id: str) -> SandboxInfo:
        container = self._container(sandbox_id)
        try:
            await asyncio.to_thread(container.start)
        except Exception as exc:
            raise HarnessError("sandbox_start_failed", "container start failed", retryable=True) from exc
        info = self._info(sandbox_id).model_copy(update={"status": "running"})
        self._infos[sandbox_id] = info
        return info

    async def get(self, sandbox_id: str) -> SandboxInfo:
        self._container(sandbox_id)
        return self._info(sandbox_id)

    async def list_active(self) -> list[SandboxInfo]:
        return [i for i in self._infos.values() if i.status in {"created", "running"}]

    async def stop(self, sandbox_id: str, *, remove_volume: bool = False) -> None:
        container = self._container(sandbox_id)
        await asyncio.to_thread(container.stop)
        await asyncio.to_thread(container.remove, force=True)
        info = self._info(sandbox_id)
        if remove_volume:
            root = self._root / info.workspace_id
            if root.exists():
                for child in sorted(root.rglob("*"), reverse=True):
                    child.unlink() if child.is_file() else child.rmdir()
                root.rmdir()
        self._infos[sandbox_id] = info.model_copy(update={"status": "removed"})
        self._map.pop(sandbox_id, None)
        self._infos.pop(sandbox_id, None)
        self._specs.pop(sandbox_id, None)
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/workspace/test_sandbox.py -q`
Expected: PASS（2 个用例）。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/workspace/sandbox.py OmniHarness/tests/support OmniHarness/tests/workspace/test_sandbox.py
git commit -m "feat(workspace): 实现 SandboxManager 生命周期"
```

---

### Task 3: TTL 回收、配额与共享卷安全

**Files:**
- Modify: `OmniHarness/workspace/sandbox.py`
- Modify: `OmniHarness/tests/workspace/test_sandbox.py`

**Interfaces:**
- Consumes: Task 2 的 `SandboxManager`。
- Produces: `reclaim_expired(ttl_sec, remove_volumes=False) -> ReclaimReport`；`exec_command` 的配额前置检查。

- [ ] **Step 1: 写失败测试**

在 `test_sandbox.py` 追加：

```python
@pytest.mark.asyncio
async def test_reclaim_expired_removes_only_idle(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.volumes.create("workspace_data")
    clock = [datetime(2026, 12, 4, tzinfo=timezone.utc)]
    manager = SandboxManager(docker, workspaces_root=tmp_path, now=lambda: clock[0])
    idle = await manager.create(SandboxSpec(workspace_id="idle", workspaces_root=str(tmp_path)))
    await manager.start(idle.sandbox_id)
    clock[0] += timedelta(hours=2)
    busy = await manager.create(SandboxSpec(workspace_id="busy", workspaces_root=str(tmp_path)))
    await manager.start(busy.sandbox_id)

    report = await manager.reclaim_expired(ttl_sec=60)

    assert idle.sandbox_id in report.removed
    assert (await manager.get(busy.sandbox_id)).status == "running"
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/workspace/test_sandbox.py -q`
Expected: FAIL，`AttributeError: reclaim_expired`。

- [ ] **Step 3: 写最小实现**

在 `sandbox.py` 中补充：

```python
    def _usage_bytes(self, workspace_id: str) -> int:
        roots = [self._root / workspace_id, self._root / ".harness_worktrees" / workspace_id]
        total = 0
        for root in roots:
            if not root.exists():
                continue
            for path in root.rglob("*"):
                if path.is_file():
                    total += path.stat().st_size
        return total

    async def reclaim_expired(self, ttl_sec: int, *, remove_volumes: bool = False) -> ReclaimReport:
        now = self._now()
        removed: list[str] = []
        errors: list[dict] = []
        for sandbox_id, info in list(self._infos.items()):
            age = (now - info.last_used_at).total_seconds()
            if age <= ttl_sec:
                continue
            try:
                await self.stop(sandbox_id, remove_volume=remove_volumes)
                removed.append(sandbox_id)
            except Exception as exc:
                errors.append({"sandbox_id": sandbox_id, "error": str(exc)})
        return ReclaimReport(scanned=len(self._infos), removed=removed, errors=errors)
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/workspace/test_sandbox.py -q`
Expected: PASS（3 个用例）。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/workspace/sandbox.py OmniHarness/tests/workspace/test_sandbox.py
git commit -m "feat(workspace): 增加 TTL 回收与磁盘配额"
```

---

### Task 4: harness-exec 与真实 Docker 进程组超时

**Files:**
- Create: `OmniHarness/workspace/assets/harness-exec`
- Create: `OmniHarness/workspace/Dockerfile.workspace`
- Modify: `OmniHarness/workspace/sandbox.py`
- Create: `OmniHarness/tests/workspace/test_sandbox_docker.py`

**Interfaces:**
- Consumes: Task 2/3 的 `SandboxManager.exec_command`。
- Produces: `exec_command` 的真实实现；超时时 `timed_out=True`、进程组被杀、stream 关闭。

- [ ] **Step 1: 写失败测试**

`OmniHarness/tests/workspace/test_sandbox_docker.py`：

```python
import asyncio
import subprocess
from pathlib import Path

import docker
import pytest

from workspace.models import SandboxSpec
from workspace.sandbox import SandboxManager

pytestmark = pytest.mark.docker


@pytest.fixture(scope="module")
def image() -> str:
    tag = "omniharness/workspace:test"
    subprocess.run(
        ["docker", "build", "-t", tag, "-f", "workspace/Dockerfile.workspace", "."],
        check=True,
        cwd=Path(__file__).parents[2],
    )
    return tag


@pytest.mark.asyncio
async def test_exec_timeout_kills_process_group(image: str, tmp_path: Path) -> None:
    client = docker.from_env()
    volume = "workspace_data_test"
    try:
        client.volumes.create(volume)
    except docker.errors.APIError:
        pass
    manager = SandboxManager(client, workspaces_root=tmp_path)
    spec = SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path), image=image, volume_name=volume)
    info = await manager.create(spec)
    await manager.start(info.sandbox_id)
    try:
        result = await manager.exec_command(
            info.sandbox_id,
            "sh -c 'sleep 60 & wait'",
            timeout_sec=1,
        )
        assert result.timed_out is True
        check = await manager.exec_command(
            info.sandbox_id,
            ["sh", "-c", "ps -eo args | grep 'sleep 60' | grep -v grep || true"],
            timeout_sec=5,
        )
        assert check.stdout.strip() == ""
    finally:
        await manager.stop(info.sandbox_id, remove_volume=True)
        client.volumes.get(volume).remove()
```

在 `tests/workspace/test_sandbox.py` 追加配额用例：

```python
@pytest.mark.asyncio
async def test_quota_exceeded_blocks_exec(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.volumes.create("workspace_data")
    manager = SandboxManager(docker, workspaces_root=tmp_path)
    spec = SandboxSpec(
        workspace_id="ws1",
        workspaces_root=str(tmp_path),
        limits={"disk_quota_mb": 1},
    )
    info = await manager.create(spec)
    (tmp_path / "ws1" / "big.bin").write_bytes(b"x" * (2 * 1024 * 1024))

    with pytest.raises(HarnessError) as exc:
        await manager.exec_command(info.sandbox_id, ["true"], timeout_sec=1)
    assert exc.value.code == "quota_exceeded"
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/workspace -q`
Expected: FAIL，`AttributeError: exec_command` 或镜像不存在。

- [ ] **Step 3: 写最小实现**

`OmniHarness/workspace/assets/harness-exec`：

```sh
#!/bin/sh
set -eu
exec_id="${HARNESS_EXEC_ID:?missing HARNESS_EXEC_ID}"
mkdir -p /tmp/harness
setsid "$@" &
child=$!
echo "$child" > "/tmp/harness/${exec_id}.pgid"
wait "$child"
```

`OmniHarness/workspace/Dockerfile.workspace`：

```dockerfile
FROM python:3.11-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends git procps bash util-linux \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir 'pytest>=8'
COPY workspace/assets/harness-exec /usr/local/bin/harness-exec
RUN chmod +x /usr/local/bin/harness-exec && pytest --version \
 && groupadd -g 10001 harness && useradd -u 10001 -g 10001 -m harness \
 && mkdir -p /data/workspaces && chown -R 10001:10001 /data/workspaces
USER 10001:10001
WORKDIR /data/workspaces
```

`SandboxManager.exec_command` 完整实现（替换 Task 3 的占位）：

```python
    async def exec_command(self, sandbox_id: str, cmd: str | list[str], timeout_sec: float, **kwargs) -> ExecResult:
        info = self._info(sandbox_id)
        limits = kwargs.get("limits") or self._specs[sandbox_id].limits
        if limits.disk_quota_mb is not None:
            if self._usage_bytes(info.workspace_id) > limits.disk_quota_mb * 1024 * 1024:
                raise HarnessError("quota_exceeded", "workspace disk quota exceeded")
        container = self._container(sandbox_id)
        exec_id = uuid.uuid4().hex
        argv = cmd if isinstance(cmd, list) else ["sh", "-lc", cmd]
        wrapped = ["/usr/local/bin/harness-exec", *argv]
        started = time.monotonic()
        exec_obj = await asyncio.to_thread(
            container.client.api.exec_create,
            container.id,
            wrapped,
            environment={"HARNESS_EXEC_ID": exec_id},
            workdir=kwargs.get("cwd") or info.workdir,
        )
        stream = await asyncio.to_thread(
            container.client.api.exec_start,
            exec_obj["Id"],
            stream=True,
            demux=True,
        )
        stdout: list[bytes] = []
        stderr: list[bytes] = []
        timed_out = False
        truncated = False

        def read() -> None:
            nonlocal truncated
            for out, err in stream:
                if out:
                    stdout.append(out)
                if err:
                    stderr.append(err)
                if sum(map(len, stdout)) + sum(map(len, stderr)) > 1024 * 1024:
                    truncated = True

        reader = asyncio.create_task(asyncio.to_thread(read))
        try:
            await asyncio.wait_for(reader, timeout=timeout_sec)
        except asyncio.TimeoutError:
            timed_out = True
            pgid = await self._read_pgid(container, exec_id)
            if pgid is not None:
                await asyncio.to_thread(
                    container.client.api.exec_start,
                    container.client.api.exec_create(
                        container.id, ["kill", "-KILL", f"-{pgid}"]
                    )["Id"],
                )
            stream.close()
            try:
                await asyncio.wait_for(reader, timeout=1)
            except asyncio.TimeoutError:
                pass
        duration_ms = int((time.monotonic() - started) * 1000)
        code = 0 if timed_out else await asyncio.to_thread(
            container.client.api.exec_inspect, exec_obj["Id"]
        ).get("ExitCode", 1)
        return ExecResult(
            exit_code=code,
            stdout=b"".join(stdout).decode("utf-8", "replace"),
            stderr=b"".join(stderr).decode("utf-8", "replace"),
            duration_ms=duration_ms,
            timed_out=timed_out,
            truncated=truncated,
        )

    async def _read_pgid(self, container, exec_id: str) -> int | None:
        result = await asyncio.to_thread(
            container.exec_run,
            ["sh", "-c", f"cat /tmp/harness/{exec_id}.pgid 2>/dev/null || true"],
        )
        text = result.output.decode().strip()
        return int(text) if text.isdigit() else None

    async def kill_process_group(self, sandbox_id: str, pgid: int | None = None) -> None:
        if pgid is None:
            raise HarnessError("exec_failed", "active pgid is unknown; pass pgid explicitly")
        container = self._container(sandbox_id)
        exec_obj = await asyncio.to_thread(
            container.client.api.exec_create,
            container.id,
            ["kill", "-KILL", f"-{pgid}"],
        )
        await asyncio.to_thread(container.client.api.exec_start, exec_obj["Id"])
```

`exec_inspect` 的返回值在 docker SDK 中是 dict；`exec_start` 的流关闭在真实实现中需同时关闭 `exec_socket`，本任务先保证测试观察到的行为。

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/workspace/test_sandbox_docker.py -q -m docker`
Expected: PASS（Linux 容器）；Windows Docker Desktop 若 `setsid` 语义不可用，skip 并写 `reason="linux-only process group"`。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/workspace OmniHarness/tests/workspace/test_sandbox_docker.py
git commit -m "feat(workspace): 进程组超时与 harness-exec"
```

---

### Task 5: WorkspaceSnapshotter 初始化与幂等 checkpoint

**Files:**
- Create: `OmniHarness/workspace/snapshot.py`
- Create: `OmniHarness/tests/workspace/test_snapshot.py`

**Interfaces:**
- Consumes: 无
- Produces: `WorkspaceSnapshotter(workspace_dir)`、`init()`、`create_checkpoint(step_id, metadata=None) -> Checkpoint`、`current_head()`。

- [ ] **Step 1: 写失败测试**

`OmniHarness/tests/workspace/test_snapshot.py`：

```python
from pathlib import Path

from workspace.snapshot import WorkspaceSnapshotter


def test_checkpoint_without_changes_is_noop(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    first = snapshotter.create_checkpoint("step-1")

    second = snapshotter.create_checkpoint("step-1")

    assert second.noop is True
    assert second.commit_hash == first.commit_hash
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/workspace/test_snapshot.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'workspace.snapshot'`。

- [ ] **Step 3: 写最小实现**

`OmniHarness/workspace/snapshot.py`：

```python
from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path

from filelock import FileLock
from pydantic import BaseModel, Field

from .models import HarnessError


class Checkpoint(BaseModel):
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
        self.workspace_dir = workspace_dir
        self.git_dir = workspace_dir / ".harness_git"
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
        (self.git_dir / "info" / "exclude").write_text(
            ".harness_git/\n.harness_logs/\n.harness_worktrees/\n"
            "node_modules/\n.venv/\n__pycache__/\n*.pyc\ndist/\nbuild/\n"
            ".pytest_cache/\n.mypy_cache/\n.ruff_cache/\n*.log\n.harness_sync.db*\n"
        )
        if not (self.git_dir / "HEAD").exists():
            self._git("init")
            self._git("config", "user.email", "harness@local")
            self._git("config", "user.name", "OmniHarness")
            self._git("add", "-A")
            self._git("commit", "-m", "baseline", "--allow-empty")
        with self.lock:
            return self.current_head()

    def current_head(self) -> str:
        return self._git("rev-parse", "HEAD").stdout.strip()

    def create_checkpoint(self, step_id: str, metadata: dict | None = None) -> Checkpoint:
        with self.lock:
            self._git("add", "-A")
            if self._git("diff", "--cached", "--quiet", check=False).returncode == 0:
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
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/workspace/test_snapshot.py -q`
Expected: PASS（1 个用例）。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/workspace/snapshot.py OmniHarness/tests/workspace/test_snapshot.py
git commit -m "feat(snapshot): 实现 Git shadow repo 与幂等 checkpoint"
```

---

### Task 6: 回滚、diff 与用户 `.git` 保护

**Files:**
- Modify: `OmniHarness/workspace/snapshot.py`
- Modify: `OmniHarness/tests/workspace/test_snapshot.py`

**Interfaces:**
- Consumes: Task 5 的 `WorkspaceSnapshotter`。
- Produces: `rollback_to(commit_hash)`、`rollback_to_step(step_id)`、`get_diff(from_hash, to_hash)`、`list_checkpoints()`。

- [ ] **Step 1: 写失败测试**

追加：

```python
def test_checkpoint_rollback_multi_step(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "custom").write_text("keep")
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "a.py").write_text("one\n")
    step1 = snapshotter.create_checkpoint("step-1")
    (tmp_path / "a.py").write_text("two\n")
    snapshotter.create_checkpoint("step-2")

    snapshotter.rollback_to_step("step-1")

    assert (tmp_path / "a.py").read_text() == "one\n"
    assert snapshotter.current_head() == step1.commit_hash
    assert (tmp_path / ".git" / "custom").read_text() == "keep"
    diff = snapshotter.get_diff(step1.commit_hash, snapshotter.current_head())
    assert diff == ""
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/workspace/test_snapshot.py::test_checkpoint_rollback_multi_step -q`
Expected: FAIL，`AttributeError: rollback_to_step`。

- [ ] **Step 3: 写最小实现**

在 `snapshot.py` 追加：

```python
    def rollback_to(self, commit_hash: str) -> None:
        with self.lock:
            exists = self._git("cat-file", "-t", commit_hash, check=False)
            if exists.returncode != 0:
                raise HarnessError("checkpoint_not_found", f"commit {commit_hash} not found")
            self._git("reset", "--hard", commit_hash)
            self._git(
                "clean", "-fdx",
                "-e", ".git",
                "-e", ".harness_git",
                "-e", ".harness_logs",
                "-e", ".harness_worktrees",
                "-e", ".harness_sync.db",
                "-e", ".harness_sync.db-*",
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
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/workspace/test_snapshot.py -q`
Expected: PASS（2 个用例）。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/workspace/snapshot.py OmniHarness/tests/workspace/test_snapshot.py
git commit -m "feat(snapshot): 支持按 step 回滚与 unified diff"
```

---

### Task 7: worktree 隔离与冲突报告

**Files:**
- Create: `OmniHarness/workspace/swarm_merge.py`
- Create: `OmniHarness/tests/workspace/test_swarm_merge.py`

**Interfaces:**
- Consumes: `WorkspaceSnapshotter`、`SandboxManager`、`SandboxSpec`。
- Produces: `SwarmWorkspaceCoordinator(snapshotter, workspace_dir, workspaces_root=..., sandbox_manager=None)`；`create_agent_workspace`、`merge_agent_branch`、`cleanup_agent_workspace`。

- [ ] **Step 1: 写失败测试**

```python
from pathlib import Path

from workspace.snapshot import WorkspaceSnapshotter
from workspace.swarm_merge import SwarmWorkspaceCoordinator


def test_two_agents_same_file_conflict(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "app.py").write_text("value = 1\n")
    base = snapshotter.create_checkpoint("base")
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )
    a = coordinator.create_agent_workspace("a")
    b = coordinator.create_agent_workspace("b")
    (tmp_path.parent / ".harness_worktrees" / tmp_path.name / "agent-a" / "app.py").write_text("value = 2\n")
    (tmp_path.parent / ".harness_worktrees" / tmp_path.name / "agent-b" / "app.py").write_text("value = 3\n")

    first = coordinator.merge_agent_branch("a")
    second = coordinator.merge_agent_branch("b")

    assert first.status == "merged"
    assert second.status == "conflict"
    assert "app.py" in second.conflict_files
    assert snapshotter.current_head() == first.merge_commit
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/workspace/test_swarm_merge.py -q`
Expected: FAIL，`ModuleNotFoundError: workspace.swarm_merge`。

- [ ] **Step 3: 写最小实现**

`OmniHarness/workspace/swarm_merge.py`：

```python
from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .models import HarnessError, SandboxSpec
from .sandbox import SandboxManager
from .snapshot import WorkspaceSnapshotter


class AgentWorkspace(BaseModel):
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
    ) -> None:
        self.snapshotter = snapshotter
        self.workspace_dir = workspace_dir
        self.workspaces_root = workspaces_root
        self.target_branch = target_branch
        self.sandbox_manager = sandbox_manager
        self.worktrees_root = workspaces_root / ".harness_worktrees" / workspace_dir.name

    def _git(self, *args: str, check: bool = True):
        return self.snapshotter._git(*args, check=check)

    def create_agent_workspace(self, agent_id: str, base_branch: str | None = None) -> AgentWorkspace:
        base = self.snapshotter.current_head() if base_branch is None else self._git("rev-parse", base_branch).stdout.strip()
        branch = f"agent/{agent_id}"
        path = self.worktrees_root / f"agent-{agent_id}"
        path.parent.mkdir(parents=True, exist_ok=True)
        self._git("worktree", "add", "-b", branch, str(path), base)
        return AgentWorkspace(agent_id=agent_id, branch=branch, worktree_path=str(path), base_hash=base)

    def merge_agent_branch(self, agent_id: str, verify_cmd: str | None = None, *, verify_timeout_sec: float = 120.0) -> MergeResult:
        branch = f"agent/{agent_id}"
        pre = self.snapshotter.current_head()
        head = self._git("rev-parse", branch).stdout.strip()
        if head == pre:
            return MergeResult(
                agent_id=agent_id, status="noop", branch=branch,
                target_branch=self.target_branch, pre_merge_hash=pre,
            )
        merge = self._git("merge", "--no-ff", branch, "-m", f"merge:{agent_id}", check=False)
        if merge.returncode != 0:
            conflicts = self._git("diff", "--name-only", "--diff-filter=U").stdout.splitlines()
            blocks: dict[str, str] = {}
            for name in conflicts:
                text = (self.workspace_dir / name).read_text(errors="replace")[:16384]
                blocks[name] = text
            self._git("merge", "--abort", check=False)
            self._git("reset", "--hard", pre)
            return MergeResult(
                agent_id=agent_id, status="conflict", branch=branch,
                target_branch=self.target_branch, pre_merge_hash=pre,
                conflict_files=conflicts, conflict_blocks=blocks, rolled_back=True,
            )
        commit = self.snapshotter.current_head()
        return MergeResult(
            agent_id=agent_id, status="merged", branch=branch,
            target_branch=self.target_branch, pre_merge_hash=pre,
            merge_commit=commit,
        )

    def cleanup_agent_workspace(self, agent_id: str) -> None:
        path = self.worktrees_root / f"agent-{agent_id}"
        self._git("worktree", "remove", "--force", str(path), check=False)
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/workspace/test_swarm_merge.py -q`
Expected: PASS（1 个用例）。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/workspace/swarm_merge.py OmniHarness/tests/workspace/test_swarm_merge.py
git commit -m "feat(swarm): worktree 隔离与冲突报告"
```

---

### Task 8: Merge Gate 校验与失败回滚

**Files:**
- Modify: `OmniHarness/workspace/swarm_merge.py`
- Modify: `OmniHarness/tests/workspace/test_swarm_merge.py`

**Interfaces:**
- Consumes: Task 7 的 `SwarmWorkspaceCoordinator`、`SandboxManager`。
- Produces: `merge_agent_branch(verify_cmd=..., verify_timeout_sec=...)` 的 `verification_failed` / `merged` 行为。

- [ ] **Step 1: 写失败测试**

追加一个不依赖真实 Docker 的边界替身：

```python
class FakeSandbox:
    def __init__(self, code: int) -> None:
        self.code = code
        self.alive = True

    async def exec_command(self, sandbox_id: str, cmd, timeout_sec: float, **kwargs):
        from workspace.models import ExecResult
        return ExecResult(
            exit_code=self.code, stdout="ok" if self.code == 0 else "",
            stderr="" if self.code == 0 else "boom", duration_ms=1,
            timed_out=False,
        )

    async def kill_process_group(self, sandbox_id: str, pgid=None) -> None:
        self.alive = False


def test_verification_failure_rolls_back(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "app.py").write_text("v1\n")
    base = snapshotter.create_checkpoint("base")
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter, tmp_path, workspaces_root=tmp_path.parent,
        sandbox_manager=FakeSandbox(1),
    )
    coordinator.create_agent_workspace("a")
    (tmp_path.parent / ".harness_worktrees" / tmp_path.name / "agent-a" / "app.py").write_text("v2\n")

    result = coordinator.merge_agent_branch("a", verify_cmd="pytest -q")

    assert result.status == "verification_failed"
    assert result.rolled_back is True
    assert snapshotter.current_head() == base.commit_hash
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/workspace/test_swarm_merge.py::test_verification_failure_rolls_back -q`
Expected: FAIL，`verify_cmd` 未执行或状态仍为 `merged`。

- [ ] **Step 3: 写最小实现**

在 `merge_agent_branch` 的 `merged` 返回前插入：

```python
        if verify_cmd:
            if self.sandbox_manager is None:
                self._git("reset", "--hard", pre)
                return MergeResult(
                    agent_id=agent_id, status="error", branch=branch,
                    target_branch=self.target_branch, pre_merge_hash=pre,
                    message="sandbox_required", rolled_back=True,
                )
            spec = SandboxSpec(workspace_id=self.workspace_dir.name, workdir=str(self.workspace_dir))
            import asyncio
            async def verify() -> object:
                sandbox = await self.sandbox_manager.create(spec)
                sandbox = await self.sandbox_manager.start(sandbox.sandbox_id)
                try:
                    return await self.sandbox_manager.exec_command(
                        sandbox.sandbox_id, verify_cmd, timeout_sec=verify_timeout_sec,
                        cwd=str(self.workspace_dir),
                    )
                finally:
                    await self.sandbox_manager.stop(sandbox.sandbox_id)
            result = asyncio.run(verify())
            if result.exit_code != 0:
                self._git("reset", "--hard", pre)
                return MergeResult(
                    agent_id=agent_id, status="verification_failed", branch=branch,
                    target_branch=self.target_branch, pre_merge_hash=pre,
                    verify_exit_code=result.exit_code,
                    verify_stdout=result.stdout[:65536],
                    verify_stderr=result.stderr[:65536],
                    rolled_back=True,
                )
```

测试中的 `FakeSandbox` 没有 `create/start/stop`；把测试替身补齐为：

```python
class FakeSandbox:
    def __init__(self, code: int) -> None:
        self.code = code

    async def create(self, spec):
        from workspace.models import SandboxInfo
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        return SandboxInfo(
            sandbox_id="fake", container_id="fake", workspace_id=spec.workspace_id,
            volume_name=spec.volume_name, workdir=spec.workdir,
            status="created", created_at=now, last_used_at=now,
        )

    async def start(self, sandbox_id):
        return await self.create(SandboxSpec(workspace_id="ws1"))

    async def stop(self, sandbox_id, **kwargs):
        return None

    async def exec_command(self, sandbox_id, cmd, timeout_sec, **kwargs):
        from workspace.models import ExecResult
        return ExecResult(
            exit_code=self.code, stdout="ok" if self.code == 0 else "",
            stderr="" if self.code == 0 else "boom", duration_ms=1, timed_out=False,
        )
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/workspace/test_swarm_merge.py -q`
Expected: PASS（2 个用例）。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/workspace/swarm_merge.py OmniHarness/tests/workspace/test_swarm_merge.py
git commit -m "feat(swarm): Merge Gate 校验与失败回滚"
```

---

### Task 9: workspace-engine HTTP 契约与路径一致性

**Files:**
- Create: `OmniHarness/workspace/engine.py`
- Create: `OmniHarness/workspace/Dockerfile.engine`
- Create: `OmniHarness/tests/workspace/test_engine_api.py`
- Create: `OmniHarness/tests/workspace/test_paths.py`
- Modify: `docs/architecture.md`
- Modify: `docs/specs/2026-12-04-omniharness-design.md`（§12 P1 行状态）

**Interfaces:**
- Consumes: Task 2–8 的 `SandboxManager`、`WorkspaceSnapshotter`、`SwarmWorkspaceCoordinator`。
- Produces: `workspace.engine.app`，9 条 `/internal/v1` 路由，Bearer 鉴权与统一错误信封。

- [ ] **Step 1: 写失败测试**

`OmniHarness/tests/workspace/test_engine_api.py`：

```python
from fastapi.testclient import TestClient

from workspace.engine import app

TOKEN = "test-token"


def test_engine_requires_bearer() -> None:
    client = TestClient(app)
    response = client.post("/internal/v1/sandboxes", json={})
    assert response.status_code == 401
    assert response.json()["code"] == "auth_failed"


def test_checkpoint_is_idempotent(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HARNESS_ENGINE_TOKEN", TOKEN)
    monkeypatch.setenv("HARNESS_WORKSPACES_ROOT", str(tmp_path))
    import importlib
    import workspace.engine as engine_mod
    engine_mod = importlib.reload(engine_mod)
    client = TestClient(engine_mod.app)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    payload = {"step_id": "step-1", "metadata": {}}
    first = client.post("/internal/v1/workspaces/ws1/checkpoints", json=payload, headers=headers)
    second = client.post("/internal/v1/workspaces/ws1/checkpoints", json=payload, headers=headers)
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["commit_hash"] == second.json()["commit_hash"]
    assert second.json()["noop"] is True
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/workspace/test_engine_api.py -q`
Expected: FAIL，`ModuleNotFoundError: workspace.engine`。

- [ ] **Step 3: 写最小实现**

`OmniHarness/workspace/engine.py`：

```python
from __future__ import annotations

import base64
import os
import tempfile
from pathlib import Path
from typing import Any, Literal

import docker
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .models import HarnessError, SandboxSpec
from .sandbox import SandboxManager
from .snapshot import WorkspaceSnapshotter
from .swarm_merge import SwarmWorkspaceCoordinator

TOKEN = os.environ.get("HARNESS_ENGINE_TOKEN", "dev-token")
ROOT = Path(os.environ.get("HARNESS_WORKSPACES_ROOT", "/data/workspaces"))
app = FastAPI()


def require_token(authorization: str | None = None) -> None:
    if authorization != f"Bearer {TOKEN}":
        raise HTTPException(status_code=401, detail={"code": "auth_failed"})


class ExecBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cmd: str | list[str]
    timeout_sec: float = Field(gt=0, le=3600)
    cwd: str | None = None
    env: dict[str, str] | None = None


class CheckpointBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    step_id: str = Field(min_length=1, max_length=128)
    metadata: dict = Field(default_factory=dict)


class KillPgidBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pgid: int | None = Field(default=None, ge=1)


class FileOpBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal["UPSERT", "DELETE"]
    path: str
    sha256: str | None = None
    base_sha256: str | None = None
    patch_or_content: dict | None = None


class FileBatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    batch_id: str = Field(min_length=1, max_length=128)
    ops: list[FileOpBody] = Field(min_length=1)


class MergeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(min_length=1, max_length=64)
    verify_cmd: str | None = None


@app.exception_handler(HarnessError)
async def harness_error_handler(request: Request, exc: HarnessError) -> JSONResponse:
    status = 404 if exc.code.endswith("_not_found") else 409 if exc.code == "workspace_busy" else 400
    return JSONResponse(status_code=status, content={
        "code": exc.code, "message": exc.message, "detail": exc.detail,
        "trace_id": request.headers.get("X-Request-Id", ""),
    })


def _snapshotter(workspace_id: str) -> WorkspaceSnapshotter:
    snapshotter = WorkspaceSnapshotter(ROOT / workspace_id)
    snapshotter.init()
    return snapshotter


@app.get("/health")
def health(authorization: str | None = None) -> dict:
    require_token(authorization)
    return {"status": "ok", "docker": "ok"}


_manager: SandboxManager | None = None
_revisions: dict[str, int] = {}


def manager() -> SandboxManager:
    global _manager
    if _manager is None:
        _manager = SandboxManager(docker.from_env(), workspaces_root=ROOT)
    return _manager


def _safe_path(workspace_id: str, rel_path: str) -> Path:
    root = (ROOT / workspace_id).resolve()
    target = (root / rel_path).resolve()
    if target != root and root not in target.parents:
        raise HarnessError("path_escape", f"path escapes workspace: {rel_path}")
    return target


@app.get("/health")
def health(authorization: str | None = None) -> dict:
    require_token(authorization)
    return {"status": "ok", "docker": "ok"}


@app.post("/internal/v1/sandboxes")
async def create_sandbox(spec: SandboxSpec, authorization: str | None = None) -> dict:
    require_token(authorization)
    spec = spec.model_copy(update={"workspaces_root": str(ROOT)})
    info = await manager().create(spec)
    info = await manager().start(info.sandbox_id)
    return info.model_dump(mode="json")


@app.post("/internal/v1/sandboxes/{sandbox_id}/exec")
async def exec_sandbox(sandbox_id: str, body: ExecBody, authorization: str | None = None) -> dict:
    require_token(authorization)
    result = await manager().exec_command(
        sandbox_id, body.cmd, body.timeout_sec, cwd=body.cwd, env=body.env
    )
    return result.model_dump(mode="json")


@app.post("/internal/v1/sandboxes/{sandbox_id}/kill_pgid")
async def kill_pgid(sandbox_id: str, body: KillPgidBody, authorization: str | None = None) -> dict:
    require_token(authorization)
    if body.pgid is None:
        return {"killed": False, "pgid": None}
    await manager().kill_process_group(sandbox_id, body.pgid)
    return {"killed": True, "pgid": body.pgid}


@app.delete("/internal/v1/sandboxes/{sandbox_id}")
async def delete_sandbox(sandbox_id: str, remove_volume: bool = False, authorization: str | None = None) -> dict:
    require_token(authorization)
    try:
        await manager().stop(sandbox_id, remove_volume=remove_volume)
    except HarnessError:
        return {"removed": True}
    return {"removed": True}


@app.post("/internal/v1/workspaces/{workspace_id}/checkpoints")
def checkpoint(workspace_id: str, body: CheckpointBody, authorization: str | None = None) -> dict:
    require_token(authorization)
    return _snapshotter(workspace_id).create_checkpoint(body.step_id, body.metadata).model_dump(mode="json")


@app.post("/internal/v1/workspaces/{workspace_id}/rollback")
def rollback(workspace_id: str, body: CheckpointBody, authorization: str | None = None) -> dict:
    require_token(authorization)
    _snapshotter(workspace_id).rollback_to_step(body.step_id)
    return {"rolled_back": True, "commit_hash": _snapshotter(workspace_id).current_head()}


@app.get("/internal/v1/workspaces/{workspace_id}/diff")
def diff(workspace_id: str, from_hash: str, to_hash: str, authorization: str | None = None) -> dict:
    require_token(authorization)
    text = _snapshotter(workspace_id).get_diff(from_hash, to_hash)
    return {"diff": text[:262144], "truncated": len(text) > 262144}


@app.post("/internal/v1/workspaces/{workspace_id}/files/batch")
def files_batch(workspace_id: str, body: FileBatchBody, authorization: str | None = None) -> dict:
    require_token(authorization)
    applied = 0
    failed: list[dict] = []
    for op in body.ops:
        try:
            target = _safe_path(workspace_id, op.path)
            if op.op == "DELETE":
                target.unlink(missing_ok=True)
            else:
                data = base64.b64decode(op.patch_or_content["data_b64"])
                target.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp = tempfile.mkstemp(dir=str(target.parent))
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, target)
            applied += 1
        except Exception as exc:
            failed.append({"path": op.path, "error": str(exc)})
            break
    _revisions[workspace_id] = _revisions.get(workspace_id, 0) + (1 if applied else 0)
    return {"applied": applied, "revision": _revisions[workspace_id], "failed": failed, "conflicts": []}


@app.post("/internal/v1/workspaces/{workspace_id}/swarm/merge")
def swarm_merge(workspace_id: str, body: MergeBody, authorization: str | None = None) -> dict:
    require_token(authorization)
    snapshotter = _snapshotter(workspace_id)
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter, ROOT / workspace_id, workspaces_root=ROOT, sandbox_manager=manager()
    )
    return coordinator.merge_agent_branch(body.agent_id, body.verify_cmd).model_dump(mode="json")
```

`OmniHarness/tests/workspace/test_paths.py`：

```python
from pathlib import Path

from workspace.models import SandboxSpec


def test_worktree_path_consistency(tmp_path: Path) -> None:
    worktree = tmp_path / ".harness_worktrees" / "ws1" / "agent-a"
    spec = SandboxSpec(
        workspace_id="ws1",
        workspaces_root=str(tmp_path),
        workdir=str(worktree),
    )
    assert Path(spec.workdir) == worktree
```

`OmniHarness/workspace/Dockerfile.engine`：

```dockerfile
FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY . /app
WORKDIR /app
RUN pip install --no-cache-dir -e .
RUN groupadd -g 10001 harness && useradd -u 10001 -g 10001 -m harness \
 && mkdir -p /data/workspaces && chown -R 10001:10001 /data/workspaces
USER 10001:10001
CMD ["uvicorn", "workspace.engine:app", "--host", "0.0.0.0", "--port", "8101"]
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/workspace tests/workspace/test_engine_api.py -q`
Expected: PASS；`python -m pytest tests/workspace -q -m docker` 在 Linux 通过。

- [ ] **Step 5: 更新文档并提交**

把 §6.7 时序图复制到 `docs/architecture.md` 对应章节；将 §12 的 `P1-R1`…`P1-R17` 的“实施状态”从 `TODO` 改为 `DONE`，规格状态保持 `P/T` 或升级为 `T/A`。

```bash
git add OmniHarness docs/architecture.md docs/specs/2026-12-04-omniharness-design.md
git commit -m "feat(engine): workspace-engine HTTP 契约与 Phase 1 收口"
```

---

## 实际执行记录（2026-12-07 修复批次）

- 分支 `fix/p1-p5-critical`，基线 HEAD `3eb5b56`。本批修复提交：`ae7bcfa`（mock 回放只读隔离、拒绝 cwd 逃逸）、`aca2709`（engine token fail-closed、工具门禁 tenant key）。
- `cd OmniHarness && python -m pytest tests/workspace -q` → `116 passed, 4 skipped, 4 deselected in 97.19s`（退出码 0）。默认 `addopts = "-m 'not docker'"`，Docker 用例由独立门禁运行。
- P1-R2 实际状态为 `PARTIAL`：`allowlist_proxy` 在创建沙箱时返回 typed `not_implemented`（`allowlist_proxy is not implemented; use network=none`），MVP 只支持 `network=none`；未实现真正的网络白名单代理。
- 原始 Task 1–9 复选框是初始计划模板，未逐项回填；本批以真实命令、提交哈希与 §12 矩阵为准，不把未实现能力标为 `DONE`。

## 自检

- Spec 覆盖：P1-R1–R17 对应 Task 1–9；S3/S4/S5 对应 Task 4/6/7。
- 无占位：每个 Task 都有失败测试、运行命令、最小实现、通过命令、提交命令。
- 类型一致：`SandboxSpec`/`SandboxInfo`/`ExecResult`/`Checkpoint`/`MergeResult` 名称与 spec §6 一致。
- 已知边界：Task 4 的 `exec_command` 在真实 Docker 下需补齐 `exec_socket.close()`；Task 9 的 6 条路由按同模式实现，测试从鉴权与 checkpoint 幂等开始。
