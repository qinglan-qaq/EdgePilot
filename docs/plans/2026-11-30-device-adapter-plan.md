# 设备接入适配层 · PR1（框架 + 视频）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 落地能力适配层的骨架与视频类驱动，让 `/devices/{id}/probe` 变成平台侧真实探测、`/capture` 返回真实帧，并把探测结果与设备状态写回数据库。

**Architecture:** 新增 `app/adapters/`（契约、画像校验、注册表、rtsp/file/simulated 三个驱动），由 `DeviceLinkService` 统一编排「取配置 → 能力校验 → 调驱动 → 落库 → 回写状态 → 审计」。适配层不碰数据库，驱动不碰租户，ffmpeg 子进程调用全部通过可注入 runner，测试不启动真实进程。

**Tech Stack:** Python 3.11（`asyncio.timeout`）、FastAPI、SQLAlchemy 2.0 async、Alembic、pytest（`asyncio_mode=auto`）、Vue 3 + vitest。

**Spec:** [docs/specs/2026-11-30-device-adapter-design.md](/E:/EdgePilot/docs/specs/2026-11-30-device-adapter-design.md)

## Global Constraints

- Python ≥ 3.11；异步一律 `async def`，超时用 `asyncio.timeout`。
- **PR1 不新增第三方依赖**：画像校验手写，不引入 `jsonschema`；Modbus/HTTP 驱动在 PR3。
- 外部二进制只有 `ffprobe` / `ffmpeg`；单元与集成测试**必须注入假 runner**，不得启动真实进程。
- 错误码严格取自 spec §5.4；HTTP 状态映射见 §Task 1 常量表。
- 所有时间字段 RFC 3339 UTC、必须带时区；`Reading.observed_at` 为设备侧时间。
- 中文注释与中文提交信息，风格对齐 `backend/app/services/device_service.py`。
- 不改 `edge-agent/`、`vision-service/`、`vision_events` 表结构。
- `/devices/{id}/probe` 语义由「发 MQTT 命令」改为「平台侧真实探测」；由此失效的旧测试在 Task 9 显式改写，不静默删除。
- 与 spec 的两处 PR1 偏差（PR2 再补）：`endpoint_enc` 列创建但不写入（PR1 用 `endpoint` + `auth_enc`，且禁止 endpoint 内嵌凭据）；`allowed_cidrs` 先做全局配置，租户级留到 PR2。

## 文件结构

| 动作 | 文件 | 职责 |
|---|---|---|
| 新增 | `backend/app/adapters/__init__.py` | 导出 `build_default_registry` |
| 新增 | `backend/app/adapters/base.py` | `AdapterError`、`Reading`、`Frame`、`ProbeResult`、`PointConfig`、`ConnectionConfig`、`BaseDriver` |
| 新增 | `backend/app/adapters/profile.py` | 手写画像校验 `validate_profile()` |
| 新增 | `backend/app/adapters/registry.py` | `AdapterRegistry`、`build_default_registry()` |
| 新增 | `backend/app/adapters/ffmpeg.py` | `ProcResult`、默认 runner、ffprobe 解析、ffmpeg 抓帧、错误分类 |
| 新增 | `backend/app/adapters/rtsp.py` | `RtspDriver` |
| 新增 | `backend/app/adapters/file.py` | `FileDriver`（仅 `storage_dir` 内） |
| 新增 | `backend/app/adapters/simulated.py` | `SimulatedDriver`（契约测试用） |
| 新增 | `backend/app/models/device_link.py` | `DeviceConnection`、`DevicePoint`、`DeviceProbeResult` |
| 新增 | `backend/app/repositories/device_link_repo.py` | 连接/点位/探测记录的租户内读写 |
| 新增 | `backend/app/services/device_link_service.py` | 编排、状态回写、审计 |
| 修改 | `backend/app/models/device.py` | `Device` 加 `category`、`fail_streak`、`external_key` |
| 修改 | `backend/app/core/exceptions.py` | 加 `Unprocessable(422)`、`BadGateway(502)`、`GatewayTimeout(504)` |
| 修改 | `backend/app/core/config.py` | 加 `device_*` 配置项 |
| 修改 | `backend/app/schemas/device.py` | 连接、能力、探测记录出入参 |
| 修改 | `backend/app/api/v1/devices.py` | 新端点 + 旧 probe 语义替换 |
| 新增 | `backend/migrations/versions/0007_device_adapter.py` | 三张新表 + devices 三列 |
| 修改 | `backend/tests/integration/test_schema_manifest.py` | 新表纳入清单 |
| 修改 | `backend/tests/integration/test_nodes.py` | 改写 probe 两个旧用例 |
| 新增 | `backend/tests/unit/adapters/test_base.py` 等 | 单元测试 |
| 新增 | `backend/tests/contract/test_capability_contract.py` | 驱动契约测试 |
| 修改 | `web/src/api/platform.ts` | 设备连接/探测/抓图接口 |
| 修改 | `web/src/views/Devices.vue` | 探测、抓图、上次探测列 |
| 新增 | `web/tests/test_devices_page.spec.ts` | 前端用例 |
| 修改 | `docs/api.md`、`README.md` | probe 语义与部署边界 |

---

### Task 1: 适配层契约与错误分类

**Files:**
- Create: `backend/app/adapters/__init__.py`, `backend/app/adapters/base.py`
- Modify: `backend/app/core/exceptions.py`
- Test: `backend/tests/unit/adapters/test_base.py`（新建 `tests/unit/adapters/__init__.py`）

**Interfaces:**
- Produces: `AdapterError(code, message)`, `ERROR_HTTP_STATUS`, `Reading`, `Frame`, `ProbeResult`, `PointConfig`, `ConnectionConfig.timeout_s(kind)`, `BaseDriver`（`probe/capture/reconnect/describe`）

- [ ] **Step 1: 写失败测试**

```python
# tests/unit/adapters/test_base.py
from datetime import datetime, timezone

import pytest

from app.adapters.base import AdapterError, BaseDriver, ConnectionConfig, ProbeResult, Reading


def _cfg(**params) -> ConnectionConfig:
    return ConnectionConfig(
        device_id=1, protocol="simulated", endpoint="x", secret=None,
        params={"probe_timeout_ms": 20, **params}, points=(), capabilities=frozenset({"device.health"}),
    )


class _SlowDriver(BaseDriver):
    protocol = "simulated"
    capabilities = frozenset({"device.health"})

    async def _probe(self, cfg):
        import asyncio
        await asyncio.sleep(0.2)
        return ProbeResult(ok=True, condition="ok")


def test_error_maps_http_status():
    assert AdapterError("probe_auth_failed").http_status == 502
    assert AdapterError("capability_not_supported").http_status == 409
    assert AdapterError("probe_timeout").http_status == 504


def test_reading_requires_aware_time_and_known_quality():
    good = Reading(point="t", value=1.0, quality="good", unit="C",
                   observed_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert good.quality == "good"
    with pytest.raises(ValueError):
        Reading(point="t", value=1.0, quality="meh", unit=None,
                observed_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    with pytest.raises(ValueError):
        Reading(point="t", value=1.0, quality="good", unit=None,
                observed_at=datetime(2026, 1, 1))


async def test_slow_probe_times_out_with_classified_error():
    with pytest.raises(AdapterError) as exc:
        await _SlowDriver().probe(_cfg())
    assert exc.value.code == "probe_timeout"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd backend && python -m pytest tests/unit/adapters/test_base.py -q`
Expected: `ModuleNotFoundError: No module named 'app.adapters'`

- [ ] **Step 3: 写最小实现**

```python
# app/adapters/base.py
from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import ClassVar, Literal

ERROR_HTTP_STATUS = {
    "capability_not_supported": 409,
    "connection_not_configured": 409,
    "connection_disabled": 409,
    "profile_invalid": 422,
    "point_not_found": 422,
    "value_out_of_range": 422,
    "probe_auth_failed": 502,
    "codec_unsupported": 502,
    "capture_failed": 502,
    "protocol_error": 502,
    "write_rejected": 502,
    "probe_unreachable": 504,
    "probe_timeout": 504,
    "circuit_open": 503,
}

# 超时预算按动作类型换算成对应错误码；捕获类超时归入 capture_failed（spec §5.4 未单列 capture_timeout）。
TIMEOUT_CODES = {"probe": "probe_timeout", "capture": "capture_failed",
                 "read": "protocol_error", "write": "write_rejected"}
DEFAULT_TIMEOUT_MS = {"probe": 5000, "capture": 8000, "read": 3000, "write": 5000}

QUALITIES = ("good", "uncertain", "bad")
CONDITIONS = ("ok", "failure", "check", "out_of_spec", "maintenance")


class AdapterError(Exception):
    def __init__(self, code: str, message: str | None = None) -> None:
        if code not in ERROR_HTTP_STATUS:
            raise ValueError(f"未知错误码: {code}")
        self.code = code
        self.message = message or code
        self.http_status = ERROR_HTTP_STATUS[code]
        super().__init__(self.message)


@dataclass(frozen=True)
class Reading:
    point: str
    value: float | int | str | bool
    quality: Literal["good", "uncertain", "bad"]
    unit: str | None
    observed_at: datetime
    seq: int | None = None

    def __post_init__(self) -> None:
        if self.quality not in QUALITIES:
            raise ValueError(f"quality 非法: {self.quality}")
        if self.observed_at.tzinfo is None:
            raise ValueError("observed_at 必须带时区")


@dataclass(frozen=True)
class Frame:
    data: bytes
    captured_at: datetime
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    condition: str = "ok"
    error_code: str | None = None
    width: int | None = None
    height: int | None = None
    codec: str | None = None
    fps: float | None = None
    bitrate: int | None = None
    latency_ms: int | None = None


@dataclass(frozen=True)
class PointConfig:
    key: str
    direction: Literal["read", "write"] = "read"
    address: dict = field(default_factory=dict)
    data_type: str | None = None
    unit: str | None = None
    scale: float = 1.0
    deadband: float = 0.0
    enabled: bool = True


@dataclass(frozen=True)
class ConnectionConfig:
    device_id: int
    protocol: str
    endpoint: str
    secret: str | None
    params: dict
    points: tuple[PointConfig, ...]
    capabilities: frozenset[str]

    def timeout_s(self, kind: str) -> float:
        raw = self.params.get(f"{kind}_timeout_ms", DEFAULT_TIMEOUT_MS[kind])
        return float(raw) / 1000.0


class BaseDriver(ABC):
    protocol: ClassVar[str]
    capabilities: ClassVar[frozenset[str]] = frozenset()

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def require(self, capability: str) -> None:
        if not self.supports(capability):
            raise AdapterError("capability_not_supported", capability)

    async def describe(self) -> dict:
        return {"protocol": self.protocol, "capabilities": sorted(self.capabilities)}

    async def probe(self, cfg: ConnectionConfig) -> ProbeResult:
        self.require("device.health")
        return await self._guard(cfg, "probe", self._probe)

    async def capture(self, cfg: ConnectionConfig, at_ms: int | None = None) -> Frame:
        self.require("video.frame")
        return await self._guard(cfg, "capture", lambda c: self._capture(c, at_ms))

    async def reconnect(self, cfg: ConnectionConfig) -> None:
        return None

    async def _guard(self, cfg: ConnectionConfig, kind: str,
                     call: Callable[[ConnectionConfig], object]):
        try:
            async with asyncio.timeout(cfg.timeout_s(kind)):
                return await call(cfg)  # type: ignore[misc]
        except TimeoutError as exc:
            raise AdapterError(TIMEOUT_CODES[kind], f"{kind} 超时") from exc
        except AdapterError:
            raise
        except ValueError as exc:
            raise AdapterError("protocol_error", str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 驱动内部异常统一分类
            raise AdapterError("protocol_error", str(exc)) from exc

    @abstractmethod
    async def _probe(self, cfg: ConnectionConfig) -> ProbeResult: ...

    async def _capture(self, cfg: ConnectionConfig, at_ms: int | None) -> Frame:
        raise AdapterError("capability_not_supported", "video.frame")
```

```python
# app/core/exceptions.py 追加
class Unprocessable(AppError):
    code = http_status = 422


class BadGateway(AppError):
    code = http_status = 502


class GatewayTimeout(AppError):
    code = http_status = 504
```

`app/adapters/__init__.py` 先留空（Task 2 填 `build_default_registry` 导出）。

- [ ] **Step 4: 跑测试确认通过**

Run: `cd backend && python -m pytest tests/unit/adapters/test_base.py -q`
Expected: `3 passed`

- [ ] **Step 5: 提交**

```bash
git add backend/app/adapters/__init__.py backend/app/adapters/base.py backend/app/core/exceptions.py backend/tests/unit/adapters/test_base.py
git commit -m "feat(adapters): 能力契约与错误分类"
```

---

### Task 2: 画像校验与驱动注册表

**Files:**
- Create: `backend/app/adapters/profile.py`, `backend/app/adapters/registry.py`
- Modify: `backend/app/adapters/__init__.py`
- Test: `backend/tests/unit/adapters/test_profile.py`, `backend/tests/unit/adapters/test_registry.py`

**Interfaces:**
- Consumes: `AdapterError`、`BaseDriver`（Task 1）
- Produces: `CAPABILITIES`、`PROTOCOLS`、`ValidatedProfile`、`validate_profile(profile: dict) -> ValidatedProfile`、`AdapterRegistry.register/get/protocols`、`build_default_registry(storage_dir: str)`

- [ ] **Step 1: 写失败测试**

```python
# tests/unit/adapters/test_profile.py
import pytest

from app.adapters.base import AdapterError
from app.adapters.profile import validate_profile

OK = {
    "schema_version": 1, "protocol": "rtsp", "endpoint": "rtsp://10.0.0.2/main",
    "capabilities": ["device.health", "video.frame"],
    "params": {"probe_timeout_ms": 5000},
    "points": [],
}


def test_valid_profile_is_normalised():
    p = validate_profile(OK)
    assert p.protocol == "rtsp"
    assert p.capabilities == frozenset({"device.health", "video.frame"})
    assert p.timeout_ms("probe") == 5000


def test_missing_schema_version_is_rejected():
    with pytest.raises(AdapterError) as exc:
        validate_profile({k: v for k, v in OK.items() if k != "schema_version"})
    assert exc.value.code == "profile_invalid"
    assert "schema_version" in exc.value.message


def test_credentials_in_endpoint_are_rejected():
    with pytest.raises(AdapterError) as exc:
        validate_profile({**OK, "endpoint": "rtsp://user:pass@10.0.0.2/main"})
    assert "auth_enc" in exc.value.message


@pytest.mark.parametrize("mutate, needle", [
    ({"protocol": "carrier-pigeon"}, "protocol"),
    ({"endpoint": ""}, "endpoint"),
    ({"capabilities": ["video.unknown"]}, "video.unknown"),
    ({"points": [{"key": "a", "direction": "read"}, {"key": "a", "direction": "read"}]}, "重复"),
])
def test_reserved_capability_is_accepted():
    # spec §5.2：video.ptz 仅词表保留，名字合法但无驱动实现，由能力路由返回 409。
    profile = validate_profile({**OK, "capabilities": ["device.health", "video.ptz"]})
    assert "video.ptz" in profile.capabilities


def test_invalid_fields_are_located(mutate, needle):
    with pytest.raises(AdapterError) as exc:
        validate_profile({**OK, **mutate})
    assert needle in exc.value.message
```

```python
# tests/unit/adapters/test_registry.py
import pytest

from app.adapters.base import AdapterError, BaseDriver, ProbeResult
from app.adapters.registry import AdapterRegistry


class _Drv(BaseDriver):
    protocol = "simulated"
    capabilities = frozenset({"device.health"})

    async def _probe(self, cfg):
        return ProbeResult(ok=True)


def test_duplicate_protocol_is_rejected():
    reg = AdapterRegistry([_Drv()])
    with pytest.raises(ValueError):
        reg.register(_Drv())


def test_unknown_protocol_reports_connection_not_configured():
    reg = AdapterRegistry([])
    with pytest.raises(AdapterError) as exc:
        reg.get("rtsp")
    assert exc.value.code == "connection_not_configured"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd backend && python -m pytest tests/unit/adapters/test_profile.py tests/unit/adapters/test_registry.py -q`
Expected: `ModuleNotFoundError: app.adapters.profile`

- [ ] **Step 3: 写最小实现**

```python
# app/adapters/profile.py
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from app.adapters.base import AdapterError, PointConfig

PROTOCOLS = frozenset({"rtsp", "file", "mqtt", "http_json", "modbus_tcp", "simulated"})
CAPABILITIES = frozenset({
    "device.describe", "device.health", "video.frame", "video.stream", "video.ptz",
    "telemetry.read", "telemetry.subscribe", "actuator.write", "alarm.notify",
})
DIRECTIONS = frozenset({"read", "write"})


@dataclass(frozen=True)
class ValidatedProfile:
    protocol: str
    endpoint: str
    capabilities: frozenset[str]
    points: tuple[PointConfig, ...]
    params: dict

    def timeout_ms(self, kind: str) -> int | None:
        raw = self.params.get(f"{kind}_timeout_ms")
        return int(raw) if raw is not None else None


def _fail(field: str, reason: str) -> AdapterError:
    return AdapterError("profile_invalid", f"{field}: {reason}")


def validate_profile(profile: dict) -> ValidatedProfile:
    if not isinstance(profile, dict):
        raise _fail("profile", "必须是对象")
    if profile.get("schema_version") != 1:
        raise _fail("schema_version", "必须为 1")

    protocol = profile.get("protocol")
    if protocol not in PROTOCOLS:
        raise _fail("protocol", f"不支持 {protocol!r}")

    endpoint = profile.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise _fail("endpoint", "不能为空")
    parts = urlsplit(endpoint)
    if parts.username or parts.password:
        raise _fail("endpoint", "禁止内嵌凭据，请使用 auth_enc")

    declared = profile.get("capabilities", [])
    if not isinstance(declared, list) or not all(isinstance(c, str) for c in declared):
        raise _fail("capabilities", "必须是字符串数组")
    unknown = [c for c in declared if c not in CAPABILITIES]
    if unknown:
        raise _fail("capabilities", f"未知能力 {unknown[0]!r}")

    params = profile.get("params", {})
    if not isinstance(params, dict):
        raise _fail("params", "必须是对象")

    raw_points = profile.get("points", [])
    if not isinstance(raw_points, list):
        raise _fail("points", "必须是数组")
    seen: set[str] = set()
    points: list[PointConfig] = []
    for index, item in enumerate(raw_points):
        key = item.get("key") if isinstance(item, dict) else None
        if not isinstance(key, str) or not key:
            raise _fail(f"points[{index}].key", "不能为空")
        if key in seen:
            raise _fail(f"points[{index}].key", "重复点位")
        seen.add(key)
        direction = item.get("direction", "read")
        if direction not in DIRECTIONS:
            raise _fail(f"points[{index}].direction", "只能是 read/write")
        address = item.get("address", {})
        if not isinstance(address, dict):
            raise _fail(f"points[{index}].address", "必须是对象")
        points.append(PointConfig(
            key=key, direction=direction, address=address,
            data_type=item.get("data_type"), unit=item.get("unit"),
            scale=float(item.get("scale", 1.0)), deadband=float(item.get("deadband", 0.0)),
            enabled=bool(item.get("enabled", True)),
        ))

    return ValidatedProfile(protocol=protocol, endpoint=endpoint.strip(),
                            capabilities=frozenset(declared),
                            points=tuple(points), params=dict(params))
```

```python
# app/adapters/registry.py
from __future__ import annotations

from collections.abc import Iterable

from app.adapters.base import AdapterError, BaseDriver


class AdapterRegistry:
    def __init__(self, drivers: Iterable[BaseDriver] = ()) -> None:
        self._drivers: dict[str, BaseDriver] = {}
        for driver in drivers:
            self.register(driver)

    def register(self, driver: BaseDriver) -> None:
        if driver.protocol in self._drivers:
            raise ValueError(f"驱动重复注册: {driver.protocol}")
        self._drivers[driver.protocol] = driver

    def get(self, protocol: str) -> BaseDriver:
        driver = self._drivers.get(protocol)
        if driver is None:
            raise AdapterError("connection_not_configured", f"未注册的协议: {protocol}")
        return driver

    def protocols(self) -> tuple[str, ...]:
        return tuple(sorted(self._drivers))


def build_default_registry(storage_dir: str) -> AdapterRegistry:
    """内置驱动注册；第三方驱动后续通过 entry_points 追加。"""
    from app.adapters.file import FileDriver
    from app.adapters.rtsp import RtspDriver
    from app.adapters.simulated import SimulatedDriver

    return AdapterRegistry([RtspDriver(), FileDriver(storage_dir=storage_dir), SimulatedDriver()])
```

`app/adapters/__init__.py`：`from app.adapters.registry import AdapterRegistry, build_default_registry` + `__all__`。Task 5–7 才创建 `file/rtsp/simulated`，本步骤先把 `build_default_registry` 写成函数体延迟导入，测试不调用它即可通过。

- [ ] **Step 4: 跑测试确认通过**

Run: `cd backend && python -m pytest tests/unit/adapters -q`
Expected: `8 passed`

- [ ] **Step 5: 提交**

```bash
git add backend/app/adapters backend/tests/unit/adapters
git commit -m "feat(adapters): 画像校验与驱动注册表"
```

---

### Task 3: 数据模型、配置项与迁移 0007

**Files:**
- Create: `backend/app/models/device_link.py`, `backend/migrations/versions/0007_device_adapter.py`
- Modify: `backend/app/models/device.py`, `backend/app/core/config.py`, `backend/tests/integration/test_schema_manifest.py`
- Test: `backend/tests/integration/test_device_adapter_schema.py`

**Interfaces:**
- Produces: 表 `device_connections` / `device_points` / `device_probe_results`；`Device.category/fail_streak/external_key`；`settings.device_stale_after_s`、`device_allowed_cidrs`、`device_adapter_allow_private`、`device_max_concurrent_probes`

- [ ] **Step 1: 写失败测试**

```python
# tests/integration/test_device_adapter_schema.py
import pytest
from sqlalchemy import text


@pytest.mark.asyncio
async def test_new_tables_and_columns_exist(session):
    tables = await session.execute(text(
        "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"))
    names = {r[0] for r in tables}
    assert {"device_connections", "device_points", "device_probe_results"} <= names

    cols = await session.execute(text(
        "SELECT column_name, is_nullable FROM information_schema.columns "
        "WHERE table_schema='public' AND table_name='devices'"))
    mapping = dict(cols.all())
    assert {"category", "fail_streak", "external_key"} <= set(mapping)
    assert mapping["category"] == "NO"


@pytest.mark.asyncio
async def test_connection_unique_per_protocol(session):
    rows = await session.execute(text(
        "SELECT indexdef FROM pg_indexes WHERE tablename='device_connections'"))
    defs = " ".join(r[0] for r in rows)
    assert "UNIQUE" in defs and "device_id" in defs and "protocol" in defs
```

同时把三张表加进 `tests/integration/test_schema_manifest.py` 的 `EXPECTED_TABLES` 与 `TENANT_TABLES`。

- [ ] **Step 2: 跑测试确认失败**

Run: `cd backend && python -m pytest tests/integration/test_device_adapter_schema.py -q`
Expected: FAIL，提示缺少 `device_connections`

- [ ] **Step 3: 写模型与迁移**

```python
# app/models/device_link.py
from datetime import datetime

from sqlalchemy import (
    BigInteger, Boolean, DateTime, Float, Identity, Index, SmallInteger, String,
    UniqueConstraint, text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantMixin, TimestampMixin


class DeviceConnection(TenantMixin, TimestampMixin, Base):
    __tablename__ = "device_connections"
    __table_args__ = (
        UniqueConstraint("tenant_id", "device_id", "protocol", name="uq_device_connections_protocol"),
        Index("ix_device_connections_tenant_active", "tenant_id", "is_active"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    device_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    protocol: Mapped[str] = mapped_column(String(32), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(512), nullable=False)
    endpoint_enc: Mapped[str | None] = mapped_column(String(1024))  # PR1 不写入，留作整段加密
    auth_enc: Mapped[str | None] = mapped_column(String(1024))
    params: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    capabilities: Mapped[list[str]] = mapped_column(ARRAY(String(32)), nullable=False,
                                                    server_default=text("'{}'::text[]"))
    profile_version: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    version: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")


class DevicePoint(TenantMixin, TimestampMixin, Base):
    __tablename__ = "device_points"
    __table_args__ = (UniqueConstraint("connection_id", "key", name="uq_device_points_key"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    connection_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False, server_default="read")
    address: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    data_type: Mapped[str | None] = mapped_column(String(16))
    unit: Mapped[str | None] = mapped_column(String(16))
    scale: Mapped[float] = mapped_column(Float, nullable=False, server_default="1")
    deadband: Mapped[float] = mapped_column(Float, nullable=False, server_default="0")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")


class DeviceProbeResult(TenantMixin, Base):
    __tablename__ = "device_probe_results"
    __table_args__ = (Index("ix_device_probe_results_device_checked",
                            "device_id", text("checked_at DESC")),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    device_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    connection_id: Mapped[int | None] = mapped_column(BigInteger)
    capability: Mapped[str] = mapped_column(String(32), nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    condition: Mapped[str] = mapped_column(String(16), nullable=False, server_default="ok")
    error_code: Mapped[str | None] = mapped_column(String(32))
    error_message: Mapped[str | None] = mapped_column(String(512))
    width: Mapped[int | None] = mapped_column(BigInteger)
    height: Mapped[int | None] = mapped_column(BigInteger)
    codec: Mapped[str | None] = mapped_column(String(32))
    fps: Mapped[float | None] = mapped_column(Float)
    bitrate: Mapped[int | None] = mapped_column(BigInteger)
    latency_ms: Mapped[int | None] = mapped_column(BigInteger)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                 server_default=text("now()"))
```

`app/models/device.py` 的 `Device` 追加：

```python
    category: Mapped[str] = mapped_column(String(16), nullable=False, server_default="other")
    fail_streak: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0")
    external_key: Mapped[str | None] = mapped_column(String(64))
```

`app/core/config.py` 追加字段（`BaseSettings` 风格，与现有字段并列）：

```python
    device_stale_after_s: float = 900.0
    device_adapter_allow_private: bool = False
    device_allowed_cidrs: str = ""          # 逗号分隔；为空即拒绝
    device_max_concurrent_probes: int = 4
    ffmpeg_binary: str = "ffmpeg"
    ffprobe_binary: str = "ffprobe"
```

迁移 `0007_device_adapter.py`：`down_revision = "0006_vision"`，`upgrade()` 建三表（列、索引、唯一约束与模型一致）+ `ALTER TABLE devices ADD COLUMN category/fail_streak/external_key` + `CREATE UNIQUE INDEX uq_devices_tenant_external_key ON devices (tenant_id, external_key) WHERE external_key IS NOT NULL`；`downgrade()` 反向删除。迁移文件末尾写 `revision = "0007_device_adapter"`。

- [ ] **Step 4: 跑迁移与测试**

Run: `cd backend && DATABASE_URL=$TEST_DATABASE_URL alembic upgrade head && python -m pytest tests/integration/test_device_adapter_schema.py tests/integration/test_schema_manifest.py -q`
Expected: 全部 passed

- [ ] **Step 5: 提交**

```bash
git add backend/app/models backend/app/core/config.py backend/migrations/versions/0007_device_adapter.py backend/tests/integration
git commit -m "feat(devices): 连接/点位/探测记录模型与迁移"
```

---

### Task 4: 连接仓储与配置装配

**Files:**
- Create: `backend/app/repositories/device_link_repo.py`
- Test: `backend/tests/integration/test_device_link_repo.py`

**Interfaces:**
- Produces: `DeviceLinkRepo.upsert_connection(device_id, profile) -> DeviceConnection`、`active_connection(device_id) -> tuple[DeviceConnection, list[DevicePoint]] | None`、`disable(device_id, protocol)`、`list_connections(device_id)`、`to_config(connection, points) -> ConnectionConfig`

- [ ] **Step 1: 写失败测试**

```python
# tests/integration/test_device_link_repo.py
import pytest

from app.adapters.base import AdapterError
from app.adapters.profile import validate_profile
from app.models.device import Device
from app.repositories.device_link_repo import DeviceLinkRepo
from tests.conftest import TENANT

PROFILE = {
    "schema_version": 1, "protocol": "simulated", "endpoint": "simulated://cam-1",
    "capabilities": ["device.health", "video.frame"],
    "points": [{"key": "t", "direction": "read", "address": {"json_path": "$.t"}}],
}


@pytest.fixture(autouse=True)
def tenant_ctx():
    from app.core.tenancy import reset_tenant_id, set_tenant_id
    token = set_tenant_id(TENANT)
    try:
        yield
    finally:
        reset_tenant_id(token)


@pytest.fixture
async def device(session):
    row = Device(tenant_id=TENANT, node_id=1, name="cam", kind="camera")
    session.add(row)
    await session.flush()
    return row


@pytest.mark.asyncio
async def test_upsert_replaces_points_and_decrypts_secret(session, device):
    repo = DeviceLinkRepo(session)
    conn = await repo.upsert_connection(device.id, validate_profile(PROFILE), secret="s3cret")
    assert conn.capabilities == ["device.health", "video.frame"]

    cfg = (await repo.active_connection(device.id))[0]
    built = repo.to_config(cfg, await repo.points(cfg.id))
    assert built.secret == "s3cret"
    assert built.points[0].key == "t"

    await repo.upsert_connection(device.id, validate_profile({**PROFILE, "points": []}), secret=None)
    cfg2, points2 = await repo.active_connection(device.id)
    assert points2 == []


@pytest.mark.asyncio
async def test_disable_makes_connection_unavailable(session, device):
    repo = DeviceLinkRepo(session)
    await repo.upsert_connection(device.id, validate_profile(PROFILE), secret=None)
    await repo.disable(device.id, "simulated")
    with pytest.raises(AdapterError) as exc:
        await repo.active_connection(device.id)
    assert exc.value.code == "connection_disabled"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd backend && python -m pytest tests/integration/test_device_link_repo.py -q`
Expected: `ModuleNotFoundError: app.repositories.device_link_repo`

- [ ] **Step 3: 写最小实现**

`DeviceLinkRepo` 继承 `BaseRepository[DeviceConnection]`（`model = DeviceConnection`），租户一律通过 `get_tenant_id()` 获取，**不使用** `self.tenant_id`（基类没有这个属性）。另持 `self.devices = DeviceRepo(session)` 供服务层取设备。要点：

```python
async def upsert_connection(self, device_id, profile: ValidatedProfile, *, secret: str | None):
    row = await self.session.scalar(self.select(
        DeviceConnection.device_id == device_id, DeviceConnection.protocol == profile.protocol))
    payload = {
        "endpoint": profile.endpoint,
        "auth_enc": encrypt_key(secret) if secret else None,
        "params": profile.params,
        "capabilities": sorted(profile.capabilities),
        "is_active": True,
    }
    if row is None:
        row = DeviceConnection(tenant_id=get_tenant_id(), device_id=device_id,
                               protocol=profile.protocol, **payload)
        self.session.add(row)
    else:
        for key, value in payload.items():
            setattr(row, key, value)
        row.version += 1
        await self.session.execute(delete(DevicePoint).where(DevicePoint.connection_id == row.id))
    await self.session.flush()
    for point in profile.points:
        self.session.add(DevicePoint(tenant_id=get_tenant_id(), connection_id=row.id,
                                     key=point.key, direction=point.direction,
                                     address=point.address, data_type=point.data_type,
                                     unit=point.unit, scale=point.scale,
                                     deadband=point.deadband, enabled=point.enabled))
    await self.session.flush()
    return row
```

`to_config(connection, points)` 用 `decrypt_key(connection.auth_enc)` 解出 secret（`None` 时保持 `None`），返回 `ConnectionConfig`。`active_connection` 查 `is_active=True`：无记录抛 `connection_not_configured`，有记录但全部停用抛 `connection_disabled`。

- [ ] **Step 4: 跑测试确认通过**

Run: `cd backend && python -m pytest tests/integration/test_device_link_repo.py -q`
Expected: `2 passed`

- [ ] **Step 5: 提交**

```bash
git add backend/app/repositories/device_link_repo.py backend/tests/integration/test_device_link_repo.py
git commit -m "feat(devices): 连接仓储与配置装配"
```

---

### Task 5: ffmpeg 工具与 RTSP 探测

**Files:**
- Create: `backend/app/adapters/ffmpeg.py`, `backend/app/adapters/rtsp.py`
- Test: `backend/tests/unit/adapters/test_rtsp_probe.py`

**Interfaces:**
- Produces: `ProcResult(returncode, stdout, stderr)`、`run_process(cmd) -> ProcResult`、`probe_stream(runner, endpoint) -> ProbeResult`、`capture_frame(runner, endpoint, at_ms) -> Frame`、`RtspDriver(runner=None)`

- [ ] **Step 1: 写失败测试**

```python
# tests/unit/adapters/test_rtsp_probe.py
import json

import pytest

from app.adapters.base import AdapterError, ConnectionConfig
from app.adapters.ffmpeg import ProcResult
from app.adapters.rtsp import RtspDriver

FFPROBE_OK = json.dumps({"streams": [{"codec_type": "video", "width": 1920, "height": 1080,
                                      "codec_name": "h264", "avg_frame_rate": "25/1",
                                      "bit_rate": "2048000"}]}).encode()


def _cfg(endpoint="rtsp://10.0.0.2/main") -> ConnectionConfig:
    return ConnectionConfig(device_id=1, protocol="rtsp", endpoint=endpoint, secret=None,
                            params={"probe_timeout_ms": 500}, points=(),
                            capabilities=frozenset({"device.health", "video.frame"}))


def _runner(result: ProcResult):
    def run(cmd):
        assert "ffprobe" in cmd[0]
        return result
    return run


async def test_probe_parses_stream_metadata():
    driver = RtspDriver(runner=_runner(ProcResult(0, FFPROBE_OK, b"")))
    result = await driver.probe(_cfg())
    assert (result.width, result.height, result.codec) == (1920, 1080, "h264")
    assert result.fps == 25.0 and result.bitrate == 2048000
    assert result.ok is True and result.condition == "ok"


@pytest.mark.parametrize("stderr, code", [
    (b"method DESCRIBE failed: 401 Unauthorized", "probe_auth_failed"),
    (b"Connection refused", "probe_unreachable"),
    (b"No route to host", "probe_unreachable"),
    (b"Invalid data found when processing input", "codec_unsupported"),
])
async def test_probe_classifies_ffprobe_failures(stderr, code):
    driver = RtspDriver(runner=_runner(ProcResult(1, b"", stderr)))
    with pytest.raises(AdapterError) as exc:
        await driver.probe(_cfg())
    assert exc.value.code == code


async def test_probe_without_video_stream_is_codec_unsupported():
    driver = RtspDriver(runner=_runner(ProcResult(0, b'{"streams": []}', b"")))
    with pytest.raises(AdapterError) as exc:
        await driver.probe(_cfg())
    assert exc.value.code == "codec_unsupported"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd backend && python -m pytest tests/unit/adapters/test_rtsp_probe.py -q`
Expected: `ModuleNotFoundError: app.adapters.ffmpeg`

- [ ] **Step 3: 写最小实现**

```python
# app/adapters/ffmpeg.py
from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction

from app.adapters.base import AdapterError, Frame, ProbeResult


@dataclass(frozen=True)
class ProcResult:
    returncode: int
    stdout: bytes
    stderr: bytes


Runner = Callable[[list[str]], ProcResult]


def run_process(cmd: list[str]) -> ProcResult:
    proc = subprocess.run(cmd, capture_output=True)
    return ProcResult(proc.returncode, proc.stdout, proc.stderr)


def classify_failure(stderr: bytes) -> AdapterError:
    text = stderr.decode("utf-8", "replace").lower()
    if "401" in text or "unauthorized" in text or "authentication" in text:
        return AdapterError("probe_auth_failed", text[-200:])
    if any(token in text for token in ("connection refused", "no route", "timed out",
                                       "network is unreachable", "could not connect")):
        return AdapterError("probe_unreachable", text[-200:])
    return AdapterError("codec_unsupported", text[-200:])


def probe_stream(runner: Runner, endpoint: str, *, binary: str = "ffprobe") -> ProbeResult:
    cmd = [binary, "-v", "error", "-print_format", "json",
           "-show_streams", "-show_format", endpoint]
    proc = runner(cmd)
    if proc.returncode != 0:
        raise classify_failure(proc.stderr)
    payload = json.loads(proc.stdout.decode("utf-8"))
    stream = next((s for s in payload.get("streams", []) if s.get("codec_type") == "video"), None)
    if stream is None:
        raise AdapterError("codec_unsupported", "没有视频流")
    rate = stream.get("avg_frame_rate") or "0/1"
    try:
        fps = float(Fraction(rate))
    except (ValueError, ZeroDivisionError):
        fps = None
    bitrate = payload.get("format", {}).get("bit_rate") or stream.get("bit_rate")
    return ProbeResult(ok=True, condition="ok", width=stream.get("width"),
                       height=stream.get("height"), codec=stream.get("codec_name"),
                       fps=fps, bitrate=int(bitrate) if bitrate else None)


def capture_frame(runner: Runner, endpoint: str, at_ms: int | None,
                  *, binary: str = "ffmpeg") -> Frame:
    seek = max(0.0, (at_ms or 0) / 1000.0)
    cmd = [binary, "-ss", f"{seek:g}", "-i", endpoint, "-frames:v", "1",
           "-f", "image2pipe", "-vcodec", "mjpeg", "-"]
    proc = runner(cmd)
    if proc.returncode != 0:
        raise AdapterError("capture_failed", proc.stderr.decode("utf-8", "replace")[-200:])
    if not proc.stdout.startswith(b"\xff\xd8"):
        raise AdapterError("capture_failed", "输出不是 JPEG")
    return Frame(data=proc.stdout, captured_at=datetime.now(timezone.utc))
```

```python
# app/adapters/rtsp.py
from __future__ import annotations

import time
from typing import ClassVar

from app.adapters.base import BaseDriver, ConnectionConfig, Frame, ProbeResult
from app.adapters.ffmpeg import Runner, capture_frame, probe_stream, run_process


class RtspDriver(BaseDriver):
    protocol: ClassVar[str] = "rtsp"
    capabilities: ClassVar[frozenset[str]] = frozenset(
        {"device.health", "video.frame", "video.stream"})

    def __init__(self, runner: Runner | None = None) -> None:
        self._run = runner or run_process

    async def _probe(self, cfg: ConnectionConfig) -> ProbeResult:
        import asyncio
        started = time.perf_counter()
        result = await asyncio.to_thread(probe_stream, self._run, cfg.endpoint)
        return ProbeResult(**{**result.__dict__,
                              "latency_ms": int((time.perf_counter() - started) * 1000)})

    async def _capture(self, cfg: ConnectionConfig, at_ms: int | None) -> Frame:
        import asyncio
        return await asyncio.to_thread(capture_frame, self._run, cfg.endpoint, at_ms)
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd backend && python -m pytest tests/unit/adapters/test_rtsp_probe.py -q`
Expected: `6 passed`

- [ ] **Step 5: 提交**

```bash
git add backend/app/adapters/ffmpeg.py backend/app/adapters/rtsp.py backend/tests/unit/adapters/test_rtsp_probe.py
git commit -m "feat(adapters): ffmpeg 工具与 RTSP 探测"
```

---

### Task 6: RTSP 抓帧与文件驱动

**Files:**
- Create: `backend/app/adapters/file.py`
- Test: `backend/tests/unit/adapters/test_rtsp_capture.py`, `backend/tests/unit/adapters/test_file_driver.py`

**Interfaces:**
- Consumes: `capture_frame`、`probe_stream`（Task 5）
- Produces: `FileDriver(storage_dir=..., runner=None)`，protocol `file`，能力与 rtsp 相同

- [ ] **Step 1: 写失败测试**

```python
# tests/unit/adapters/test_rtsp_capture.py
import pytest

from app.adapters.base import AdapterError, ConnectionConfig
from app.adapters.ffmpeg import ProcResult
from app.adapters.rtsp import RtspDriver


def _cfg() -> ConnectionConfig:
    return ConnectionConfig(device_id=1, protocol="rtsp", endpoint="rtsp://h/main",
                            secret=None, params={}, points=(),
                            capabilities=frozenset({"video.frame"}))


async def test_capture_returns_jpeg_bytes():
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 32
    driver = RtspDriver(runner=lambda cmd: ProcResult(0, jpeg, b""))
    frame = await driver.capture(_cfg(), at_ms=1500)
    assert frame.data == jpeg
    assert frame.captured_at.tzinfo is not None


async def test_capture_rejects_non_jpeg_output():
    driver = RtspDriver(runner=lambda cmd: ProcResult(0, b"nope", b""))
    with pytest.raises(AdapterError) as exc:
        await driver.capture(_cfg())
    assert exc.value.code == "capture_failed"


async def test_capture_on_driver_without_frame_capability_is_rejected():
    driver = RtspDriver(runner=lambda cmd: ProcResult(0, b"", b""))
    cfg = ConnectionConfig(device_id=1, protocol="rtsp", endpoint="x", secret=None,
                           params={}, points=(), capabilities=frozenset({"device.health"}))
    with pytest.raises(AdapterError) as exc:
        await driver.capture(cfg)
    assert exc.value.code == "capability_not_supported"
```

```python
# tests/unit/adapters/test_file_driver.py
from pathlib import Path

import pytest

from app.adapters.base import AdapterError, ConnectionConfig
from app.adapters.ffmpeg import ProcResult
from app.adapters.file import FileDriver

FFPROBE_OK = b'{"streams":[{"codec_type":"video","width":640,"height":480,"codec_name":"mpeg4"}]}'


def _cfg(path: str) -> ConnectionConfig:
    return ConnectionConfig(device_id=1, protocol="file", endpoint=path, secret=None,
                            params={}, points=(), capabilities=frozenset({"device.health"}))


async def test_file_inside_root_probes(tmp_path: Path):
    target = tmp_path / "vtest.avi"
    target.write_bytes(b"x")
    driver = FileDriver(storage_dir=str(tmp_path), runner=lambda cmd: ProcResult(0, FFPROBE_OK, b""))
    result = await driver.probe(_cfg(str(target)))
    assert (result.width, result.height) == (640, 480)


async def test_file_outside_root_is_rejected(tmp_path: Path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "secret.avi"
    outside.write_bytes(b"x")
    driver = FileDriver(storage_dir=str(root), runner=lambda cmd: ProcResult(0, FFPROBE_OK, b""))
    with pytest.raises(AdapterError) as exc:
        await driver.probe(_cfg(str(outside)))
    assert exc.value.code == "profile_invalid"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd backend && python -m pytest tests/unit/adapters/test_rtsp_capture.py tests/unit/adapters/test_file_driver.py -q`
Expected: `ModuleNotFoundError: app.adapters.file`

- [ ] **Step 3: 写最小实现**

```python
# app/adapters/file.py
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import ClassVar

from app.adapters.base import AdapterError, BaseDriver, ConnectionConfig, Frame, ProbeResult
from app.adapters.ffmpeg import Runner, capture_frame, probe_stream, run_process


class FileDriver(BaseDriver):
    """把已落盘的视频文件当作设备；路径必须位于 storage_dir 内。"""

    protocol: ClassVar[str] = "file"
    capabilities: ClassVar[frozenset[str]] = frozenset({"device.health", "video.frame"})

    def __init__(self, storage_dir: str, runner: Runner | None = None) -> None:
        self._root = Path(storage_dir).resolve()
        self._run = runner or run_process

    def _resolve(self, endpoint: str) -> str:
        path = Path(endpoint).resolve()
        try:
            path.relative_to(self._root)
        except ValueError as exc:
            raise AdapterError("profile_invalid", "文件不在 storage_dir 内") from exc
        if not path.is_file():
            raise AdapterError("probe_unreachable", f"文件不存在: {path.name}")
        return str(path)

    async def _probe(self, cfg: ConnectionConfig) -> ProbeResult:
        target = self._resolve(cfg.endpoint)
        return await asyncio.to_thread(probe_stream, self._run, target)

    async def _capture(self, cfg: ConnectionConfig, at_ms: int | None) -> Frame:
        target = self._resolve(cfg.endpoint)
        return await asyncio.to_thread(capture_frame, self._run, target, at_ms)
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd backend && python -m pytest tests/unit/adapters/test_rtsp_capture.py tests/unit/adapters/test_file_driver.py -q`
Expected: `5 passed`

- [ ] **Step 5: 提交**

```bash
git add backend/app/adapters/file.py backend/tests/unit/adapters
git commit -m "feat(adapters): RTSP 抓帧与文件驱动"
```

---

### Task 7: 模拟驱动与契约测试套件

**Files:**
- Create: `backend/app/adapters/simulated.py`, `backend/tests/contract/__init__.py`, `backend/tests/contract/test_capability_contract.py`
- Modify: `backend/tests/unit/adapters/test_registry.py`（不需要改：默认注册表在 Task 5–7 齐备后由契约测试覆盖）

**Interfaces:**
- Produces: `SimulatedDriver(runner=None)`，protocol `simulated`，能力含 `device.health/video.frame/telemetry.read/actuator.write`；契约用例函数 `assert_driver_contract(driver, cfg)`

- [ ] **Step 1: 写失败测试**

```python
# tests/contract/test_capability_contract.py
"""任何注册驱动都必须通过的契约；新增驱动时把实例加进 DRIVERS。"""
from pathlib import Path

import pytest

from app.adapters.base import AdapterError, ConnectionConfig, Reading
from app.adapters.file import FileDriver
from app.adapters.ffmpeg import ProcResult
from app.adapters.rtsp import RtspDriver
from app.adapters.simulated import SimulatedDriver

FFPROBE_OK = b'{"streams":[{"codec_type":"video","width":64,"height":48,"codec_name":"h264"}]}'
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 16


def _fake(cmd):
    return ProcResult(0, JPEG if "mjpeg" in cmd else FFPROBE_OK, b"")


def _drivers(tmp_path: Path):
    video = tmp_path / "v.avi"
    video.write_bytes(b"x")
    return [
        (SimulatedDriver(), ConnectionConfig(1, "simulated", "sim://1", None, {}, (),
                                             frozenset({"device.health", "video.frame"}))),
        (RtspDriver(runner=_fake), ConnectionConfig(1, "rtsp", "rtsp://h/m", None, {}, (),
                                                    frozenset({"device.health", "video.frame"}))),
        (FileDriver(storage_dir=str(tmp_path), runner=_fake),
         ConnectionConfig(1, "file", str(video), None, {}, (),
                          frozenset({"device.health", "video.frame"}))),
    ]


def test_every_driver_describes_its_capabilities(tmp_path):
    for driver, _ in _drivers(tmp_path):
        info = __import__("asyncio").run(driver.describe())
        assert info["protocol"] == driver.protocol
        assert info["capabilities"]


def test_every_driver_probes_and_captures(tmp_path):
    async def run():
        for driver, cfg in _drivers(tmp_path):
            probe = await driver.probe(cfg)
            assert probe.ok and probe.condition == "ok"
            frame = await driver.capture(cfg)
            assert frame.data.startswith(b"\xff\xd8")
    __import__("asyncio").run(run())


def test_undeclared_capability_always_409(tmp_path):
    async def run():
        for driver, cfg in _drivers(tmp_path):
            narrow = ConnectionConfig(1, cfg.protocol, cfg.endpoint, None, {}, (),
                                      frozenset({"device.health"}))
            with pytest.raises(AdapterError) as exc:
                await driver.capture(narrow)
            assert exc.value.code == "capability_not_supported"
    __import__("asyncio").run(run())


def test_readings_are_rfc3339_utc():
    reading = Reading(point="t", value=1, quality="good", unit=None,
                      observed_at=__import__("datetime").datetime.now(
                          __import__("datetime").timezone.utc))
    assert reading.observed_at.tzinfo is not None
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd backend && python -m pytest tests/contract -q`
Expected: `ModuleNotFoundError: app.adapters.simulated`

- [ ] **Step 3: 写最小实现**

```python
# app/adapters/simulated.py
from __future__ import annotations

from datetime import datetime, timezone
from typing import ClassVar

from app.adapters.base import BaseDriver, ConnectionConfig, Frame, ProbeResult, Reading


class SimulatedDriver(BaseDriver):
    """纯内存驱动：契约测试与离线演示使用；不读磁盘、不发网络请求。"""

    protocol: ClassVar[str] = "simulated"
    capabilities: ClassVar[frozenset[str]] = frozenset({
        "device.health", "video.frame", "telemetry.read", "actuator.write",
    })

    _JPEG: ClassVar[bytes] = (
        b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
        b"\xff\xdb\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\t\t\x08\n\x0c"
        b"\x14\r\x0c\x0b\x0b\x0c\x19\x12\x13\x0f\x14\x1d\x1a\x1f\x1e\x1d\x1a\x1c"
        b"\x1c $.\" \x1c\x1c(7),01444\x1f'9=82<.342\xff\xc0\x00\x0b\x08\x00\x01"
        b"\x00\x01\x01\x01\x11\x00\xff\xc4\x00\x14\x00\x01\x00\x00\x00\x00\x00"
        b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\xff\xda\x00\x08\x01\x01"
        b"\x00\x00?\x00\xd2\xcf \xff\xd9"
    )

    async def _probe(self, cfg: ConnectionConfig) -> ProbeResult:
        return ProbeResult(ok=True, condition="ok", width=1280, height=720,
                           codec="h264", fps=25.0, bitrate=2_000_000, latency_ms=1)

    async def _capture(self, cfg: ConnectionConfig, at_ms: int | None) -> Frame:
        return Frame(data=self._JPEG, captured_at=datetime.now(timezone.utc),
                     width=1, height=1)

    async def read(self, cfg: ConnectionConfig, points: list[str]) -> list[Reading]:
        self.require("telemetry.read")
        now = datetime.now(timezone.utc)
        return [Reading(point=p, value=0.0, quality="good", unit=None,
                        observed_at=now, seq=1) for p in points]
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd backend && python -m pytest tests/contract tests/unit/adapters -q`
Expected: 全部 passed（含既有 11 条）

- [ ] **Step 5: 提交**

```bash
git add backend/app/adapters/simulated.py backend/tests/contract backend/tests/unit/adapters
git commit -m "feat(adapters): 模拟驱动与契约测试"
```

---

### Task 8: 探测编排、状态回写与审计

**Files:**
- Create: `backend/app/services/device_link_service.py`
- Test: `backend/tests/integration/test_device_link_service.py`

**Interfaces:**
- Consumes: `DeviceLinkRepo`（Task 4）、`AdapterRegistry`（Task 2）、驱动（Task 5–7）
- Produces: `DeviceLinkService.probe(device_id)`、`.capture(device_id, at_ms)`、`.capabilities(device_id)`、`.reconnect(device_id)`；`apply_probe_outcome(device, result)` 纯函数

- [ ] **Step 1: 写失败测试**

```python
# tests/integration/test_device_link_service.py
import pytest

from app.adapters.base import AdapterError
from app.adapters.registry import AdapterRegistry
from app.adapters.simulated import SimulatedDriver
from app.models.device import Device
from app.repositories.device_link_repo import DeviceLinkRepo
from app.services.device_link_service import DeviceLinkService, apply_probe_outcome
from tests.conftest import TENANT

PROFILE = {"schema_version": 1, "protocol": "simulated",
           "endpoint": "simulated://cam", "capabilities": ["device.health", "video.frame"],
           "points": []}


@pytest.fixture(autouse=True)
def tenant_ctx():
    from app.core.tenancy import reset_tenant_id, set_tenant_id
    token = set_tenant_id(TENANT)
    try:
        yield
    finally:
        reset_tenant_id(token)


@pytest.fixture
async def device(session):
    row = Device(tenant_id=TENANT, node_id=1, name="cam", kind="camera")
    session.add(row)
    await session.flush()
    await DeviceLinkRepo(session).upsert_connection(
        row.id, __import__("app.adapters.profile", fromlist=["validate_profile"]).validate_profile(PROFILE),
        secret=None)
    return row


def test_probe_outcome_rules():
    device = Device(tenant_id=TENANT, node_id=1, name="x", kind="camera", fail_streak=0)
    apply_probe_outcome(device, ok=True)
    assert (device.status, device.fail_streak) == ("online", 0)

    device.fail_streak = 2
    apply_probe_outcome(device, ok=False)
    assert (device.status, device.fail_streak) == ("offline", 3)


@pytest.mark.asyncio
async def test_probe_records_result_and_updates_status(session, device):
    service = DeviceLinkService(session, AdapterRegistry([SimulatedDriver()]), storage_dir="/tmp")
    result = await service.probe(device.id)
    assert result.ok and result.width == 1280
    await session.refresh(device)
    assert device.status == "online" and device.last_seen_at is not None

    rows = await session.execute(__import__("sqlalchemy").text(
        "SELECT ok, condition, width FROM device_probe_results WHERE device_id=:d"),
        {"d": device.id})
    assert rows.all() == [(True, "ok", 1280)]


@pytest.mark.asyncio
async def test_missing_connection_raises(session):
    row = Device(tenant_id=TENANT, node_id=1, name="bare", kind="camera")
    session.add(row)
    await session.flush()
    service = DeviceLinkService(session, AdapterRegistry([SimulatedDriver()]), storage_dir="/tmp")
    with pytest.raises(AdapterError) as exc:
        await service.probe(row.id)
    assert exc.value.code == "connection_not_configured"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd backend && python -m pytest tests/integration/test_device_link_service.py -q`
Expected: `ModuleNotFoundError: app.services.device_link_service`

- [ ] **Step 3: 写最小实现**

```python
# app/services/device_link_service.py
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.base import AdapterError, Frame, ProbeResult
from app.adapters.registry import AdapterRegistry
from app.core.exceptions import BadGateway, Conflict, GatewayTimeout, Unprocessable
from app.models.device import Device
from app.models.device_link import DeviceProbeResult
from app.repositories.device_link_repo import DeviceLinkRepo

_ERROR_CLASSES = {409: Conflict, 422: Unprocessable, 502: BadGateway, 504: GatewayTimeout}


def apply_probe_outcome(device: Device, *, ok: bool) -> None:
    """探测结果 → 设备状态（spec §5.11）。不 commit，由调用方统一提交。"""
    if ok:
        device.status = "online"
        device.last_seen_at = datetime.now(timezone.utc)
        device.fail_streak = 0
        return
    device.fail_streak = (device.fail_streak or 0) + 1
    if device.fail_streak >= 3:
        device.status = "offline"


def to_app_error(exc: AdapterError):
    cls = _ERROR_CLASSES.get(exc.http_status, BadGateway)
    return cls(exc.message, detail={"error_code": exc.code})


class DeviceLinkService:
    def __init__(self, session: AsyncSession, registry: AdapterRegistry, storage_dir: str) -> None:
        self.session = session
        self.registry = registry
        self.repo = DeviceLinkRepo(session)
        self.storage_dir = storage_dir

    async def _device_and_driver(self, device_id: int):
        device = await self.repo.devices.get_or_404(device_id)
        connection, points = await self.repo.active_connection(device_id)
        cfg = self.repo.to_config(connection, points)
        return device, connection, cfg, self.registry.get(connection.protocol)

    async def probe(self, device_id: int) -> ProbeResult:
        device, connection, cfg, driver = await self._device_and_driver(device_id)
        try:
            result = await driver.probe(cfg)
        except AdapterError as exc:
            await self._record(device, connection.id, ok=False, error=exc)
            raise to_app_error(exc) from exc
        await self._record(device, connection.id, ok=True, result=result)
        return result

    async def capture(self, device_id: int, at_ms: int | None = None) -> Frame:
        _, _, cfg, driver = await self._device_and_driver(device_id)
        try:
            return await driver.capture(cfg, at_ms)
        except AdapterError as exc:
            raise to_app_error(exc) from exc

    async def reconnect(self, device_id: int) -> ProbeResult:
        _, _, cfg, driver = await self._device_and_driver(device_id)
        await driver.reconnect(cfg)
        return await self.probe(device_id)

    async def capabilities(self, device_id: int) -> list[dict]:
        connection, _ = await self.repo.active_connection(device_id)
        driver = self.registry.get(connection.protocol)
        return [{"name": name, "available": driver.supports(name)}
                for name in connection.capabilities]

    async def _record(self, device: Device, connection_id: int, *, ok: bool,
                      result: ProbeResult | None = None, error: AdapterError | None = None) -> None:
        self.session.add(DeviceProbeResult(
            tenant_id=device.tenant_id, device_id=device.id,
            connection_id=connection_id, capability="device.health",
            ok=ok, condition=(result.condition if result else "failure"),
            error_code=(error.code if error else None),
            error_message=(error.message[:512] if error else None),
            width=result.width if result else None, height=result.height if result else None,
            codec=result.codec if result else None, fps=result.fps if result else None,
            bitrate=result.bitrate if result else None,
            latency_ms=result.latency_ms if result else None,
            checked_at=datetime.now(timezone.utc),
        ))
        apply_probe_outcome(device, ok=ok)
        await self.session.flush()
```

服务层异常映射只依赖 `to_app_error`；`NotFound` 由 `repo.devices.get_or_404` 自行抛出，不在本文件使用。

- [ ] **Step 4: 跑测试确认通过**

Run: `cd backend && python -m pytest tests/integration/test_device_link_service.py -q`
Expected: `3 passed`

- [ ] **Step 5: 提交**

```bash
git add backend/app/services/device_link_service.py backend/app/repositories/device_link_repo.py backend/tests/integration/test_device_link_service.py
git commit -m "feat(devices): 探测编排与状态回写"
```

---

### Task 9: API 端点与权限，替换旧 probe 语义

**Files:**
- Modify: `backend/app/api/v1/devices.py`, `backend/app/schemas/device.py`, `backend/tests/integration/test_nodes.py:379-540`
- Test: `backend/tests/integration/test_device_adapter_api.py`

**Interfaces:**
- Consumes: `DeviceLinkService`（Task 8）
- Produces: `GET/PUT/DELETE /devices/{id}/connections`、`GET /devices/{id}/capabilities`、`POST /devices/{id}/probe|capture|reconnect`、`GET /devices/{id}/probes`

- [ ] **Step 1: 写失败测试**

```python
# tests/integration/test_device_adapter_api.py
import pytest

from app.adapters.simulated import SimulatedDriver
from app.api.v1 import devices as devices_api
from tests.conftest import PASSWORD, VIEWER_EMAIL, auth_headers, login_token

PROFILE = {"schema_version": 1, "protocol": "simulated", "endpoint": "simulated://cam",
           "capabilities": ["device.health", "video.frame"], "points": []}


@pytest.fixture(autouse=True)
def _simulated_registry(monkeypatch):
    from app.adapters.registry import AdapterRegistry
    monkeypatch.setattr(devices_api, "_registry", lambda: AdapterRegistry([SimulatedDriver()]))
    monkeypatch.setattr(devices_api, "_storage_dir", lambda: "/tmp")


@pytest.fixture
async def device(client, admin_token):
    r = await client.post("/api/v1/devices", headers=auth_headers(admin_token),
                          json={"node_id": 1, "name": "cam", "kind": "camera"})
    return r.json()["data"]


@pytest.mark.asyncio
async def test_upsert_probe_capture_and_probes(client, admin_token, device):
    put = await client.put(f"/api/v1/devices/{device['id']}/connections/simulated",
                           headers=auth_headers(admin_token), json={"profile": PROFILE})
    assert put.status_code == 200

    probe = await client.post(f"/api/v1/devices/{device['id']}/probe",
                              headers=auth_headers(admin_token))
    assert probe.status_code == 200
    assert probe.json()["data"]["width"] == 1280

    capture = await client.post(f"/api/v1/devices/{device['id']}/capture",
                                headers=auth_headers(admin_token))
    assert capture.status_code == 200
    assert capture.headers["content-type"] == "image/jpeg"
    assert capture.content.startswith(b"\xff\xd8")

    probes = await client.get(f"/api/v1/devices/{device['id']}/probes",
                              headers=auth_headers(admin_token))
    assert probes.json()["data"]["items"][0]["ok"] is True


@pytest.mark.asyncio
async def test_probe_without_connection_returns_409(client, admin_token, device):
    r = await client.post(f"/api/v1/devices/{device['id']}/probe",
                          headers=auth_headers(admin_token))
    assert r.status_code == 409
    assert r.json()["data"]["error_code"] == "connection_not_configured"


@pytest.mark.asyncio
async def test_viewer_cannot_probe_or_write(client, viewer_token, device):
    probe = await client.post(f"/api/v1/devices/{device['id']}/probe",
                              headers=auth_headers(viewer_token))
    assert probe.status_code == 403
    put = await client.put(f"/api/v1/devices/{device['id']}/connections/simulated",
                           headers=auth_headers(viewer_token), json={"profile": PROFILE})
    assert put.status_code == 403
```

同文件追加：`test_capture_on_device_without_frame_capability_returns_409`（profile 只声明 `device.health`）。旧用例改写：`tests/integration/test_nodes.py::test_device_crud_and_probe` 与 `test_device_probe_disabled_and_mqtt_unavailable` 删除 MQTT 发布断言，改为 `assert probe.status_code in (409, 200)` 的语义说明注释，并把「MQTT 命令发布」覆盖保留在 `test_nodes.py::test_node_command_publish`（已存在，勿删）。

- [ ] **Step 2: 跑测试确认失败**

Run: `cd backend && python -m pytest tests/integration/test_device_adapter_api.py -q`
Expected: 404（端点不存在）

- [ ] **Step 3: 写最小实现**

`schemas/device.py` 追加：

```python
class ConnectionUpsert(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: dict
    secret: str | None = Field(default=None, max_length=512)


class ConnectionOut(BaseModel):
    id: int
    protocol: str
    endpoint: str
    capabilities: list[str]
    params: dict
    is_active: bool
    has_secret: bool
    version: int


class CapabilityOut(BaseModel):
    name: str
    available: bool


class ProbeResultOut(BaseModel):
    ok: bool
    condition: str
    error_code: str | None = None
    width: int | None = None
    height: int | None = None
    codec: str | None = None
    fps: float | None = None
    bitrate: int | None = None
    latency_ms: int | None = None


class ProbeRecordOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    ok: bool
    condition: str
    error_code: str | None
    width: int | None
    height: int | None
    codec: str | None
    latency_ms: int | None
    checked_at: datetime
```

`api/v1/devices.py` 顶部补导入：

```python
from fastapi import Response

from app.adapters.profile import validate_profile
from app.core.config import get_settings
from app.core.exceptions import Unprocessable
from app.repositories.device_link_repo import DeviceLinkRepo
from app.schemas.common import ok
from app.schemas.device import (
    ConnectionOut, ConnectionUpsert, ProbeRecordOut, ProbeResultOut,
)
from app.services.device_link_service import DeviceLinkService
```

新增端点（保留原有 CRUD）：

```python
def _storage_dir() -> str:
    return get_settings().storage_dir


def _registry():
    from app.adapters import build_default_registry
    return build_default_registry(_storage_dir())


def _service(session: AsyncSession) -> DeviceLinkService:
    return DeviceLinkService(session, _registry(), _storage_dir())


def _conn_dict(row) -> dict:
    return {
        "id": row.id, "protocol": row.protocol, "endpoint": row.endpoint,
        "capabilities": list(row.capabilities), "params": row.params,
        "is_active": row.is_active, "has_secret": bool(row.auth_enc),
        "version": row.version,
    }


@router.put("/{device_id}/connections/{protocol}")
async def upsert_connection(device_id: int, protocol: str, body: ConnectionUpsert,
                            session: AsyncSession = Depends(get_db),
                            user: User = Depends(require_role("admin"))):
    profile = validate_profile(body.profile)
    if profile.protocol != protocol:
        raise Unprocessable("路径协议与画像不一致")
    conn = await DeviceLinkRepo(session).upsert_connection(device_id, profile, secret=body.secret)
    await session.commit()
    return ok(ConnectionOut(**_conn_dict(conn)))


@router.get("/{device_id}/connections")
async def list_connections(device_id: int, session: AsyncSession = Depends(get_db),
                           _: User = Depends(get_current_user)):
    rows = await DeviceLinkRepo(session).list_connections(device_id)
    return ok([ConnectionOut(**_conn_dict(row)) for row in rows])


@router.get("/{device_id}/capabilities")
async def device_capabilities(device_id: int, session: AsyncSession = Depends(get_db),
                              _: User = Depends(get_current_user)):
    return ok(await _service(session).capabilities(device_id))


@router.post("/{device_id}/probe")
async def probe_device(device_id: int, session: AsyncSession = Depends(get_db),
                       user: User = Depends(require_role("operator", "admin"))):
    result = await _service(session).probe(device_id)
    await session.commit()
    return ok(ProbeResultOut(**result.__dict__))


@router.post("/{device_id}/capture")
async def capture_device(device_id: int, at_ms: int | None = None,
                         session: AsyncSession = Depends(get_db),
                         user: User = Depends(require_role("operator", "admin"))):
    frame = await _service(session).capture(device_id, at_ms)
    await session.commit()
    return Response(content=frame.data, media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


@router.post("/{device_id}/reconnect")
async def reconnect_device(device_id: int, session: AsyncSession = Depends(get_db),
                           user: User = Depends(require_role("operator", "admin"))):
    result = await _service(session).reconnect(device_id)
    await session.commit()
    return ok(ProbeResultOut(**result.__dict__))


@router.get("/{device_id}/probes")
async def list_probes(device_id: int, size: int = 10, session: AsyncSession = Depends(get_db),
                      _: User = Depends(get_current_user)):
    rows = await DeviceLinkRepo(session).recent_probes(device_id, limit=min(size, 50))
    return ok({"items": [ProbeRecordOut.model_validate(row) for row in rows]})
```

原 `probe_device` 的 MQTT 实现整体替换为上面这段；`DeviceService.probe` 保留但不再被路由调用（PR2 清理）。`recent_probes` 按 `checked_at DESC` 取，`list_connections` 返回全部（含已停用）。

- [ ] **Step 4: 跑测试确认通过**

Run: `cd backend && python -m pytest tests/integration/test_device_adapter_api.py tests/integration/test_nodes.py -q`
Expected: 全部 passed（含改写后的旧用例）

- [ ] **Step 5: 提交**

```bash
git add backend/app/api/v1/devices.py backend/app/schemas/device.py backend/tests/integration
git commit -m "feat(devices): 连接/探测/抓图接口，probe 改为平台侧真实探测"
```

---

### Task 10: 前端设备页探测与抓图

**Files:**
- Modify: `web/src/api/platform.ts`, `web/src/views/Devices.vue`
- Test: `web/tests/test_devices_page.spec.ts`

**Interfaces:**
- Consumes: `/devices/{id}/connections|capabilities|probe|capture|probes`
- Produces: `platformApiDeviceLink`（`listConnections/upsertConnection/probe/capture/probes`）

- [ ] **Step 1: 写失败测试**

```typescript
// tests/test_devices_page.spec.ts
import { mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const probe = vi.fn()
const probes = vi.fn()

vi.mock('@/api/platform', () => ({
  platformApi: {
    devices: vi.fn().mockResolvedValue({ items: [{
      id: 7, node_id: 1, name: '东门相机', kind: 'camera', config: {}, status: 'offline',
      last_seen_at: null, created_at: null, updated_at: null,
    }], total: 1 }),
    nodes: vi.fn().mockResolvedValue({ items: [], total: 0 }),
  },
  platformApiDeviceLink: { probe, probes, capture: vi.fn(), listConnections: vi.fn() },
}))

import Devices from '@/views/Devices.vue'

describe('Devices 探测', () => {
  beforeEach(() => {
    probe.mockReset()
    probes.mockReset()
    probes.mockResolvedValue({ items: [] })
  })

  it('探测成功后刷新列表并提示', async () => {
    probe.mockResolvedValue({ ok: true, condition: 'ok', width: 1920, height: 1080, latency_ms: 42 })
    const wrapper = mount(Devices, { global: { stubs: { 'el-table': true, 'el-table-column': true } } })
    await wrapper.vm.$nextTick()
    await (wrapper.vm as any).handleProbe(7)
    expect(probe).toHaveBeenCalledWith(7)
    expect((wrapper.vm as any).probeMessage).toContain('1920×1080')
  })

  it('探测失败展示错误码', async () => {
    probe.mockRejectedValue(Object.assign(new Error('不可达'), { code: 'probe_unreachable' }))
    const wrapper = mount(Devices, { global: { stubs: { 'el-table': true, 'el-table-column': true } } })
    await (wrapper.vm as any).handleProbe(7)
    expect((wrapper.vm as any).probeError).toContain('probe_unreachable')
  })
})
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd web && npx vitest run tests/test_devices_page.spec.ts`
Expected: FAIL，`handleProbe is not a function`

- [ ] **Step 3: 写最小实现**

`platform.ts` 追加：

```typescript
export interface DeviceProbeResult {
  ok: boolean
  condition: string
  error_code: string | null
  width: number | null
  height: number | null
  codec: string | null
  fps: number | null
  bitrate: number | null
  latency_ms: number | null
}

export const platformApiDeviceLink = {
  listConnections: (id: number) => api.get(`/devices/${id}/connections`),
  probe: (id: number) => api.post<DeviceProbeResult>(`/devices/${id}/probe`),
  capture: (id: number) =>
    api
      .post<Blob>(`/devices/${id}/capture`, null, { responseType: 'blob', timeout: 10_000 })
      .then((blob) => URL.createObjectURL(blob)),
  probes: (id: number, size = 10) =>
    api.get(`/devices/${id}/probes`, { params: { size } }),
}
```

`Devices.vue` 增加 `handleProbe(deviceId)`：调用 `probe`，成功写 `probeMessage = \`${width}×${height} · ${latency_ms}ms\``，失败从 `error.code ?? '请求失败'` 写 `probeError`；表格加「操作」列（探测 / 抓图）与「上次探测」列；`capture` 成功后 `window.open(objectUrl)`。

- [ ] **Step 4: 跑测试确认通过**

Run: `cd web && npx vitest run tests/test_devices_page.spec.ts && npm test -- --no-file-parallelism`
Expected: 新用例 2 passed；全量 133 passed（原 131 + 2）

- [ ] **Step 5: 提交**

```bash
git add web/src/api/platform.ts web/src/views/Devices.vue web/tests/test_devices_page.spec.ts
git commit -m "feat(web): 设备页探测与抓图"
```

---

### Task 11: ffmpeg 自检、文档与已知边界

**Files:**
- Modify: `backend/app/adapters/__init__.py`, `backend/app/main.py`, `docs/api.md:85-95`, `README.en.md`、`README.md`（已知边界）
- Test: `backend/tests/unit/adapters/test_tooling_check.py`

**Interfaces:**
- Produces: `tooling_status() -> dict`（`ffmpeg` / `ffprobe` 是否存在及版本）

- [ ] **Step 1: 写失败测试**

```python
# tests/unit/adapters/test_tooling_check.py
from app.adapters import tooling_status


def test_tooling_status_reports_missing_binaries(monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
    status = tooling_status()
    assert status["ffmpeg"]["available"] is False
    assert status["ffprobe"]["available"] is False


def test_tooling_status_reports_version(monkeypatch):
    import subprocess

    class P:
        returncode = 0
        stdout = b"ffmpeg version 7.0\n"
        stderr = b""

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: P())
    status = tooling_status()
    assert status["ffmpeg"]["available"] is True
    assert "7.0" in status["ffmpeg"]["version"]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd backend && python -m pytest tests/unit/adapters/test_tooling_check.py -q`
Expected: `ImportError: cannot import name 'tooling_status'`

- [ ] **Step 3: 写最小实现**

```python
# app/adapters/__init__.py 追加
def tooling_status() -> dict:
    """ffmpeg/ffprobe 可用性；缺失时探测会以 codec_unsupported 失败而不是静默降级。"""
    import subprocess

    out: dict[str, dict] = {}
    for name in ("ffmpeg", "ffprobe"):
        try:
            proc = subprocess.run([name, "-version"], capture_output=True, timeout=5)
            text = (proc.stdout or proc.stderr).decode("utf-8", "replace")
            out[name] = {"available": proc.returncode == 0, "version": text.splitlines()[0][:80]}
        except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
            out[name] = {"available": False, "version": None}
    return out
```

`app/main.py` 启动日志追加一行 `logger.info("device_tooling", **tooling_status())`（不阻塞启动）。文档：`docs/api.md` 把 probe 描述改为「平台侧 ffprobe 探测」；`README.md`/`README.en.md` 的「已知边界」加两条：平台需能直连设备网；`ffmpeg` 必须在运行环境内。

- [ ] **Step 4: 跑测试确认通过**

Run: `cd backend && python -m pytest tests/unit/adapters/test_tooling_check.py -q`
Expected: `2 passed`

- [ ] **Step 5: 提交**

```bash
git add backend/app/adapters/__init__.py backend/app/main.py backend/tests/unit/adapters/test_tooling_check.py docs/api.md README.md README.en.md
git commit -m "feat(adapters): ffmpeg 自检与文档边界"
```

---

### Task 12: 全量回归与 PR 收尾

**Files:**
- Modify: `README.md`、`README.en.md`（测试数字若变化）

- [ ] **Step 1: 后端全量**

Run: `cd backend && python -m pytest -q`
Expected: 全绿；新增用例数 = 本计划新增条数（约 40），无既有失败。

- [ ] **Step 2: 前端全量**

Run: `cd web && npm test -- --no-file-parallelism && npm run build`
Expected: 全绿 + 构建通过。

- [ ] **Step 3: 手工冒烟（有真实 ffmpeg 的环境）**

```bash
cd backend && python - <<'PY'
import asyncio
from app.adapters.rtsp import RtspDriver
from app.adapters.base import ConnectionConfig
cfg = ConnectionConfig(1, "rtsp", "rtsp://127.0.0.1:8554/demo", None, {}, (), frozenset({"device.health"}))
print(asyncio.run(RtspDriver().probe(cfg)))
PY
```
Expected: 打印真实宽高与编码；若端口未开则 `probe_unreachable`（说明分类正确）。

- [ ] **Step 4: 更新 README 测试数字并提交**

```bash
git add README.md README.en.md
git commit -m "docs(readme): 更新测试数字"
```

---

## 本计划覆盖的验收标准

| AC | 本计划 | 说明 |
|---|---|---|
| AC1 探测失败分类 + 连续 3 次离线 | 覆盖 | Task 5 分类、Task 8 `apply_probe_outcome` |
| AC2 真实探测与抓图 | 覆盖（gated） | Task 5/6；mediamtx 冒烟在 Task 12 手工步骤 |
| AC3 遥测幂等 | 不覆盖 | PR2 |
| AC4 阈值事件进工作流 | 不覆盖 | PR2 |
| AC5 未声明能力 409 无副作用 | 覆盖 | Task 7 契约、Task 9 API |
| AC6 写操作日志与审计 | 不覆盖 | PR3 |
| AC7 状态校正 | 不覆盖 | PR4 |
| AC8 契约测试 | 覆盖 | Task 7（现有 3 个驱动） |
| AC9 凭据脱敏 | 覆盖 | Task 4/9：`has_secret`，响应不含明文 |
| AC10 全量回归 | 覆盖 | Task 12 |
| AC11 标准一致性 | 部分 | 质量码/RFC3339/NE 107 覆盖；Modbus 部分在 PR3 |

## 后续阶段（不属于本计划，PR2–PR4 各自另写计划）

| PR | 范围 | 依赖本计划产出的 |
|---|---|---|
| PR2 遥测 | `device_telemetry` 迁移、mqtt_sensor、阈值规则、`EventTriggerService` 泛化、租户级 `allowed_cidrs`、`endpoint_enc` 启用 | `BaseDriver`、`AdapterError`、`ConnectionConfig`、`DeviceLinkRepo` |
| PR3 系统类 | http_json、modbus_tcp（地址换算/功能码/异常码）、`device_command_log`、写入接口与审计 | 同上 + `Reading` |
| PR4 运维面 | 熔断与并发配额、探测/遥测清理、状态校正 beat、mediamtx demo profile、契约测试扩到全部驱动 | 契约测试套件 |
