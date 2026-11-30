# 视觉闭环补齐实施计划（Vision Closed Loop Completion）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 `9eedb98` 提交的 25 个视觉闭环测试转绿：证据截图、事件快照双根、视觉链路 Trace、单任务删除、默认置信度 0.6。

**Architecture:** 纯增量修改三处既有链路：vision-service 在抽帧循环里写证据 JPEG 并把相对路径写进 artifact；主平台入库时把路径映射到事件 `snapshot_path`，按事件来源选择快照根；`VisionResultService.ingest` 用真实时间戳补记一条 `vision_task` Trace；新增 admin 的 DELETE 路由复用既有清理服务。

**Tech Stack:** Python 3.11、FastAPI、SQLAlchemy 2.0 async、Alembic、OpenCV（vision-service）、pytest、PostgreSQL。

**Spec:** `docs/specs/2026-12-01-vision-closed-loop-design.md`（§5、§13 是实现契约）

## Global Constraints

- 只做本计划列出的改动；不重构事件中心、工作流执行器、Tracer 的其他行为。
- 所有新增注释用中文，风格与现有文件一致；不新增第三方依赖。
- 时间一律使用 timezone-aware UTC；事件 `occurred_at` 的既有语义不变。
- 视觉服务只负责检测与证据落盘；业务事件、Agent、Workflow 仍由主平台管理。
- 不伪造检测结果、不生成占位截图；证据写失败只降级。
- 不新增消息队列；不引入 Celery 之外的任务系统。
- 状态值继续使用 `running`，文档声明其等价于提示词中的 `processing`。
- 每个任务结束必须提交一次，提交信息使用任务内给出的原文。

### 本机执行环境（子代理必读）

- 视觉服务测试：`cd vision-service && ./.venv/Scripts/python.exe -m pytest ...`
- 后端测试使用 Anaconda 环境与重映射端口（Windows 排除 5433）：
  ```bash
  cd backend
  TEST_DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
  DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
  OBS_ENABLED=false \
  F:/Anaconda_env/edgepilot/python.exe -m pytest tests/... -q
  ```
- 首次运行集成测试需要 `edgepilot_test` 库已存在；迁移由 `migrated_db` 夹具自动执行到 head。

## 文件结构

| 文件 | 责任 | 动作 |
| --- | --- | --- |
| `vision-service/app/config.py` | 证据截图四个配置项 | 修改 |
| `vision-service/app/evidence.py` | 单帧证据 JPEG：阈值判定、画框、原子写、上限统计 | 新建 |
| `vision-service/app/standardize.py` | `make_frame` 透传可选 `evidence` | 修改 |
| `vision-service/app/inference.py` | 逐帧调用 writer、写 `summary.evidence` | 修改 |
| `vision-service/tests/fakes.py` | 假帧无法编码 JPEG，默认关闭证据 | 修改 |
| `backend/app/observability/tracer.py` | `start_trace/start_span` 可选 `start_time` | 修改 |
| `backend/app/observability/span.py` | `finish/close` 可选 `end_time` | 修改 |
| `backend/app/services/vision_event_service.py` | 候选与入库带 `snapshot_path` | 修改 |
| `backend/app/services/event_service.py` | 快照按来源选根 | 修改 |
| `backend/app/api/v1/events.py` | `get_vision_storage_dir` 依赖 | 修改 |
| `backend/app/services/vision_trace.py` | 一条 Trace + 四段 span 的记录器 | 新建 |
| `backend/app/services/vision_result_service.py` | ingest 接入 Trace、事件阶段计时 | 修改 |
| `backend/migrations/versions/0008_vision_trace.py` | `vision_tasks.trace_id` | 新建 |
| `backend/app/models/vision.py` | `trace_id` 列 | 修改 |
| `backend/app/schemas/vision.py` | `VisionTaskOut.trace_id` | 修改 |
| `backend/app/services/vision_cleanup_service.py` | `purge_task` 公共方法 | 修改 |
| `backend/app/api/v1/vision.py` | `DELETE /vision/tasks/{uid}` | 修改 |
| `backend/app/core/config.py` | `vision_default_conf=0.6` | 修改 |
| `backend/tests/integration/test_schema_manifest.py` | 声明新增列 | 修改 |

AC 覆盖：AC1/AC2 → Task 1–2、4–5；AC3 → Task 2（失败降级）；AC5 → Task 4、6；AC7 → Task 7；AC8 → Task 6（trigger span）；AC10 → Task 6；AC11 前端项本轮不做；AC12 → Task 9 全量回归。

---

### Task 1: vision-service 证据 writer 与配置

**Files:**
- Modify: `vision-service/app/config.py:60-125`
- Create: `vision-service/app/evidence.py`
- Test: `vision-service/tests/test_evidence.py`（已存在，4 个红用例）

**Interfaces:**
- Produces: `Settings.evidence_enabled/evidence_conf/evidence_max/evidence_quality`
- Produces: `EvidenceStats(written: int, truncated: bool)`、`EvidenceWriter(settings).write(job_dir, frame_id, frame, detections) -> str | None`、`.stats`

- [ ] **Step 1: 运行红测试确认当前失败原因**

```bash
cd vision-service
./.venv/Scripts/python.exe -m pytest tests/test_evidence.py -q
```
Expected: 4 failed，`ModuleNotFoundError: app.evidence` 或 `Settings.__init__() got an unexpected keyword argument 'evidence_conf'`。

- [ ] **Step 2: 在 Settings 中增加四个字段**

`vision-service/app/config.py` 的 `Settings` 字段区（`target_samples` 之后）：

```python
    evidence_enabled: bool = True
    evidence_conf: float = 0.6
    evidence_max: int = 200
    evidence_quality: int = 80
```

`from_env` 的 `replace(...)` 中追加：

```python
            evidence_enabled=_env_bool("VISION_EVIDENCE_ENABLED", defaults.evidence_enabled),
            evidence_conf=_env_float("VISION_EVIDENCE_CONF", defaults.evidence_conf),
            evidence_max=_env_int("VISION_EVIDENCE_MAX", defaults.evidence_max),
            evidence_quality=_env_int("VISION_EVIDENCE_QUALITY", defaults.evidence_quality),
```

- [ ] **Step 3: 新建 `vision-service/app/evidence.py`**

```python
"""证据截图：把命中 person 阈值的帧写成带框 JPEG。

只负责单帧写盘；阈值、画框、原子写与上限计数都在这里，
引擎只决定何时调用。任何失败都降级返回 ``None``，绝不向推理抛异常。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Settings

logger = logging.getLogger(__name__)

EVIDENCE_DIR = "evidence"


@dataclass(frozen=True)
class EvidenceStats:
    written: int
    truncated: bool


def _box(detection: dict[str, Any]) -> tuple[int, int, int, int]:
    bbox = detection.get("bbox") or {}
    return (
        int(round(float(bbox.get("x1", 0.0)))),
        int(round(float(bbox.get("y1", 0.0)))),
        int(round(float(bbox.get("x2", 0.0)))),
        int(round(float(bbox.get("y2", 0.0)))),
    )


class EvidenceWriter:
    """单任务证据写入器；实例内的计数器就是单任务上限。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._written = 0
        self._truncated = False

    @property
    def stats(self) -> EvidenceStats:
        return EvidenceStats(written=self._written, truncated=self._truncated)

    def write(
        self,
        job_dir: Path,
        frame_id: int,
        frame: Any,
        detections: list[dict[str, Any]],
    ) -> str | None:
        subjects = [
            detection
            for detection in detections
            if detection.get("class_name") == "person"
            and float(detection.get("confidence") or 0.0) >= self._settings.evidence_conf
        ]
        if not subjects:
            return None
        if self._written >= self._settings.evidence_max:
            self._truncated = True
            return None

        try:
            import cv2

            drawn = frame.copy()
            height, width = drawn.shape[:2]
            thickness = max(2, min(4, int(round(min(width, height) / 320)) or 2))
            for detection in subjects:
                x1, y1, x2, y2 = _box(detection)
                cv2.rectangle(drawn, (x1, y1), (x2, y2), (0, 220, 80), thickness)
                label = f"person {float(detection.get('confidence') or 0.0):.2f}"
                cv2.putText(
                    drawn,
                    label,
                    (x1, max(12, y1 - 6)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.5,
                    (0, 220, 80),
                    1,
                    cv2.LINE_AA,
                )
            ok, buffer = cv2.imencode(
                ".jpg", drawn, [cv2.IMWRITE_JPEG_QUALITY, int(self._settings.evidence_quality)]
            )
            if not ok:
                return None

            target_dir = Path(job_dir) / EVIDENCE_DIR
            target_dir.mkdir(parents=True, exist_ok=True)
            relative = f"{EVIDENCE_DIR}/frame-{int(frame_id):08d}.jpg"
            target = Path(job_dir) / relative
            temporary = target.with_suffix(".jpg.tmp")
            temporary.write_bytes(buffer.tobytes())
            os.replace(temporary, target)
            self._written += 1
            return relative
        except Exception as exc:  # noqa: BLE001 - 证据失败只降级
            logger.warning(
                "证据截图写入失败 frame_id=%s error=%s", frame_id, type(exc).__name__
            )
            return None
```

- [ ] **Step 4: 运行测试确认通过**

```bash
cd vision-service
./.venv/Scripts/python.exe -m pytest tests/test_evidence.py -q
```
Expected: 4 passed。

- [ ] **Step 5: 提交**

```bash
git add vision-service/app/config.py vision-service/app/evidence.py
git commit -m "feat(vision): 新增证据截图写入器与配置"
```

---

### Task 2: artifact 透传 evidence，引擎逐帧写证据

**Files:**
- Modify: `vision-service/app/standardize.py:44-56`
- Modify: `vision-service/app/inference.py:146-150, 255-282, 330-355`
- Modify: `vision-service/tests/fakes.py:136-144`
- Test: `vision-service/tests/test_standardize.py`、`vision-service/tests/test_inference_units.py`

**Interfaces:**
- Consumes: Task 1 的 `EvidenceWriter`、`EvidenceStats`
- Produces: `make_frame(..., evidence: str | None = None)`；`YoloEngine(registry, settings, evidence_writer=None)`；artifact `frames[i]["evidence"]` 与 `summary["evidence"]`

- [ ] **Step 1: 运行红测试**

```bash
cd vision-service
./.venv/Scripts/python.exe -m pytest tests/test_standardize.py::test_make_frame_keeps_optional_evidence_field tests/test_inference_units.py -q
```
Expected: 3 failed（`evidence` 关键字未支持 / 引擎不接受 `evidence_writer`）。

- [ ] **Step 2: `make_frame` 增加可选字段**

`vision-service/app/standardize.py`：

```python
def make_frame(
    *,
    frame_id: int,
    timestamp_ms: int,
    inference_ms: float,
    detections: Iterable[dict[str, Any]],
    evidence: str | None = None,
) -> dict[str, Any]:
    frame = {
        "frame_id": int(frame_id),
        "timestamp_ms": int(timestamp_ms),
        "inference_ms": round(float(inference_ms), 2),
        "detections": list(detections),
    }
    if evidence is not None:
        frame["evidence"] = evidence
    return frame
```

- [ ] **Step 3: 引擎接入 writer**

`vision-service/app/inference.py` 顶部导入：

```python
from .evidence import EvidenceWriter
```

`YoloEngine.__init__`：

```python
    def __init__(
        self,
        registry: ModelRegistry,
        settings: Settings,
        evidence_writer: EvidenceWriter | None = None,
    ) -> None:
        self.registry = registry
        self.settings = settings
        self.evidence_writer = evidence_writer
        if self.evidence_writer is None and settings.evidence_enabled:
            self.evidence_writer = EvidenceWriter(settings)
```

在 `run()` 里、`frames: list[dict[str, Any]] = []` 之后定义：

```python
        job_dir = Path(self.settings.jobs_dir) / spec.task_uid
```

把 `frames.append(make_frame(...))` 改为：

```python
                evidence_path = None
                if self.evidence_writer is not None:
                    evidence_path = self.evidence_writer.write(
                        job_dir, frame_index, frame, detections
                    )
                frames.append(
                    make_frame(
                        frame_id=frame_index,
                        timestamp_ms=timestamp_ms,
                        inference_ms=inference_ms,
                        detections=detections,
                        evidence=evidence_path,
                    )
                )
```

把末尾 `return build_artifact(...)` 改为先取 artifact 再补 summary：

```python
        artifact = build_artifact(
            task_uid=spec.task_uid,
            device_id=spec.device_id,
            filename=spec.filename or path.name,
            model=model,
            video=video,
            params={
                "conf_threshold": conf,
                "iou": iou,
                "imgsz": imgsz,
                "max_det": max_det,
                "frame_stride": stride,
                "target_samples": target_samples,
            },
            frames=frames,
            created_at=spec.created_at.astimezone(timezone.utc).isoformat(),
            finished_at=finished.isoformat(),
        )
        if self.evidence_writer is not None:
            stats = self.evidence_writer.stats
            artifact["summary"]["evidence"] = {
                "written": stats.written,
                "truncated": stats.truncated,
                "conf": self.settings.evidence_conf,
            }
        return artifact
```

- [ ] **Step 4: 测试替身默认关闭证据**

`vision-service/tests/fakes.py` 的 `make_settings` base 增加一行，避免 FakeFrame 触发 JPEG 编码：

```python
        "evidence_enabled": False,
```

- [ ] **Step 5: 运行两个测试文件**

```bash
cd vision-service
./.venv/Scripts/python.exe -m pytest tests/test_standardize.py tests/test_inference_units.py tests/test_evidence.py -q
```
Expected: 23 passed（原有 16 + 新增 7）。

- [ ] **Step 6: 提交**

```bash
git add vision-service/app/standardize.py vision-service/app/inference.py vision-service/tests/fakes.py
git commit -m "feat(vision): 推理产物携带证据截图"
```

---

### Task 3: Tracer 支持显式时间戳

**Files:**
- Modify: `backend/app/observability/tracer.py:56-172`
- Modify: `backend/app/observability/span.py:72-110, 169-200`
- Test: `backend/tests/unit/observability/test_tracer_timestamps.py`

**Interfaces:**
- Produces: `start_trace(..., start_time=None)`、`start_span(..., start_time=None)`、`SpanHandle.finish(status, *, end_time=None)`、`TraceHandle.close(status, *, end_time=None)`

- [ ] **Step 1: 运行红测试**

```bash
cd backend
TEST_DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
OBS_ENABLED=false F:/Anaconda_env/edgepilot/python.exe -m pytest tests/unit/observability/test_tracer_timestamps.py -q
```
Expected: 2 failed（`unexpected keyword argument 'start_time'`），1 passed（默认路径守卫）。

- [ ] **Step 2: 修改 `start_trace`**

签名追加参数：

```python
    def start_trace(self, name, *, source="workflow_run", user_id=None, session_id=None,
                    input=None, metadata=None, start_time=None):
```

函数体把：

```python
        trace = TraceHandle(
            tracer=self, tenant_id=tenant_id, trace_id=_hex32(),
            root_span_id=_hex16(), name=name,
            source=source, start_time=datetime.now(timezone.utc),
```

改为：

```python
        started_at = start_time or datetime.now(timezone.utc)
        trace = TraceHandle(
            tracer=self, tenant_id=tenant_id, trace_id=_hex32(),
            root_span_id=_hex16(), name=name,
            source=source, start_time=started_at,
```

- [ ] **Step 3: 修改 `start_span`**

签名追加 `start_time=None`：

```python
    def start_span(self, name, span_type, *, attempt=1, agent_id=None, agent_version=None,
                   node_id=None, tool_id=None, version=None, start_time=None):
```

构造处：

```python
        started_at = start_time or datetime.now(timezone.utc)
        span = SpanHandle(
            tracer=self, tenant_id=trace.tenant_id, trace_id=trace.trace_id,
            span_id=_hex16(),
            parent_span_id=(parent.span_id if parent else trace.root_span_id),
            name=name, span_type=span_type,
            start_time=started_at, attempt=attempt,
            agent_id=agent_id, agent_version=agent_version, node_id=node_id,
            tool_id=tool_id, version=version,
            _started=started_at.timestamp() * 1000.0,
            _prev_span=parent,
        )
```

- [ ] **Step 4: `SpanHandle.finish` 支持 `end_time`**

`backend/app/observability/span.py`：

```python
    def finish(self, status: str = "succeeded", *, end_time: datetime | None = None) -> None:
```

在 emit 之前计算时长：

```python
        duration_ms = (
            (end_time - self.start_time).total_seconds() * 1000
            if end_time is not None
            else _now_ms() - self._started
        )
```

把记录里的 `"duration_ms": _now_ms() - self._started,` 改为 `"duration_ms": duration_ms,`。

- [ ] **Step 5: `TraceHandle.close` 支持 `end_time`**

```python
    def close(self, status: str = "succeeded", *, end_time: datetime | None = None) -> None:
```

```python
        duration_ms = (
            (end_time - self.start_time).total_seconds() * 1000
            if end_time is not None
            else _now_ms() - (self.start_time.timestamp() * 1000)
        )
```

把 `"duration_ms": _now_ms() - (self.start_time.timestamp() * 1000),` 改为 `"duration_ms": duration_ms,`。

- [ ] **Step 6: 运行 Tracer 全部单测**

```bash
cd backend
TEST_DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
OBS_ENABLED=false F:/Anaconda_env/edgepilot/python.exe -m pytest tests/unit/observability -q
```
Expected: 全绿（含既有 noop/sampling/propagation 用例）。

- [ ] **Step 7: 提交**

```bash
git add backend/app/observability/tracer.py backend/app/observability/span.py
git commit -m "feat(obs): Tracer 支持显式起止时间"
```

---

### Task 4: 事件候选与入库带证据快照路径

**Files:**
- Modify: `backend/app/services/vision_event_service.py:1-30, 78-125, 191-220`
- Test: `backend/tests/unit/test_vision_rules_events.py`（3 个红用例）

**Interfaces:**
- Produces: 候选项字段 `snapshot_path: str | None`；`generate` 写入 `vision_events.snapshot_path`

- [ ] **Step 1: 运行红测试**

```bash
cd backend
TEST_DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
OBS_ENABLED=false F:/Anaconda_env/edgepilot/python.exe -m pytest tests/unit/test_vision_rules_events.py -q
```
Expected: 3 failed（KeyError `snapshot_path` / 入库字段为 None）。

- [ ] **Step 2: 增加路径判定**

文件顶部导入与常量：

```python
import re
...
_EVIDENCE_PATTERN = re.compile(r"^evidence/frame-\d{1,12}\.jpg$")


def snapshot_for(task: VisionTask, frame: dict[str, Any]) -> str | None:
    """把 artifact 里的证据路径映射为相对 vision 存储根的路径。"""
    evidence = frame.get("evidence")
    if not isinstance(evidence, str) or not _EVIDENCE_PATTERN.fullmatch(evidence):
        return None
    return f"jobs/{task.task_uid}/{evidence}"
```

- [ ] **Step 3: 候选项带字段**

`_candidate` 返回字典中、`"dedup_key"` 之前加入：

```python
        "snapshot_path": snapshot_for(task, frame),
```

- [ ] **Step 4: 入库写入**

`generate()` 的 rows 字典加入：

```python
            "snapshot_path": candidate["snapshot_path"],
```

- [ ] **Step 5: 运行测试**

```bash
cd backend
TEST_DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
OBS_ENABLED=false F:/Anaconda_env/edgepilot/python.exe -m pytest tests/unit/test_vision_rules_events.py -q
```
Expected: 16 passed。

- [ ] **Step 6: 提交**

```bash
git add backend/app/services/vision_event_service.py
git commit -m "feat(vision): 事件携带证据快照路径"
```

---

### Task 5: 快照按事件来源选择根目录

**Files:**
- Modify: `backend/app/services/event_service.py:89-100`
- Modify: `backend/app/api/v1/events.py:27-30, 91-101`
- Test: `backend/tests/integration/test_events_api.py`（1 个红用例）

**Interfaces:**
- Produces: `EventService.snapshot_file(row, storage_dir, vision_root=None)`；`get_vision_storage_dir()` 依赖

- [ ] **Step 1: 运行红测试**

```bash
cd backend
TEST_DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
OBS_ENABLED=false F:/Anaconda_env/edgepilot/python.exe -m pytest tests/integration/test_events_api.py -q
```
Expected: 1 failed（`ImportError: cannot import name 'get_vision_storage_dir'`）。

- [ ] **Step 2: 修改服务签名**

```python
    def snapshot_file(
        self,
        row: VisionEvent,
        storage_dir: str | Path,
        vision_root: str | Path | None = None,
    ) -> tuple[Path, str]:
        """返回快照绝对路径与 media type；无快照/越界/文件缺失统一 404。"""
        if not row.snapshot_path:
            raise NotFound("事件没有快照")
        payload = row.payload or {}
        root = vision_root if payload.get("source") == "video_upload" and vision_root else storage_dir
        try:
            path = resolve_snapshot_path(root, row.snapshot_path)
        except ValueError:
            raise NotFound("快照不存在") from None
        if not path.is_file():
            raise NotFound("快照不存在")
        media_type = IMAGE_MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")
        return path, media_type
```

- [ ] **Step 3: 路由增加依赖**

`backend/app/api/v1/events.py` 的 `get_storage_dir` 之后：

```python
def get_vision_storage_dir() -> str:
    """视觉事件快照根；与 storage_dir 分开，测试可 override。"""
    return str(get_settings().vision_storage_root())
```

路由参数与调用：

```python
@router.get("/{event_id}/snapshot")
async def get_event_snapshot(
    event_id: int,
    storage_dir: str = Depends(get_storage_dir),
    vision_root: str = Depends(get_vision_storage_dir),
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> FileResponse:
    service = EventService(session)
    row = await service.get(event_id)
    path, media_type = service.snapshot_file(row, storage_dir, vision_root)
    return FileResponse(path, media_type=media_type)
```

- [ ] **Step 4: 运行事件接口测试**

```bash
cd backend
TEST_DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
OBS_ENABLED=false F:/Anaconda_env/edgepilot/python.exe -m pytest tests/integration/test_events_api.py -q
```
Expected: 7 passed（既有 6 + 新增 1）。

- [ ] **Step 5: 提交**

```bash
git add backend/app/services/event_service.py backend/app/api/v1/events.py
git commit -m "feat(events): 视频事件快照按 vision 根解析"
```

---

### Task 6: 视觉链路 Trace 与 `trace_id`

**Files:**
- Create: `backend/migrations/versions/0008_vision_trace.py`
- Modify: `backend/app/models/vision.py:37-70`
- Modify: `backend/app/schemas/vision.py:38-68`
- Create: `backend/app/services/vision_trace.py`
- Modify: `backend/app/services/vision_result_service.py:72-166`
- Test: `backend/tests/integration/test_vision_trace.py`、`backend/tests/integration/test_vision_api.py::test_task_list_and_detail_expose_trace_id`
- Test: `backend/tests/integration/test_vision_completion.py::test_ingest_persists_snapshot_path_from_frame_evidence`（同一次 ingest 的副作用）

**Interfaces:**
- Consumes: Task 3 的显式时间戳；Task 4 的 `snapshot_for`
- Produces: `VisionTaskTrace(task, remote_state).start()/stage()/close()`；`vision_tasks.trace_id`；`VisionTaskOut.trace_id`

- [ ] **Step 1: 运行红测试**

```bash
cd backend
TEST_DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
OBS_ENABLED=false F:/Anaconda_env/edgepilot/python.exe -m pytest \
  tests/integration/test_vision_trace.py \
  tests/integration/test_vision_api.py::test_task_list_and_detail_expose_trace_id \
  tests/integration/test_vision_completion.py::test_ingest_persists_snapshot_path_from_frame_evidence -q
```
Expected: 5 failed（无 trace 记录、`trace_id` 不支持、事件无 snapshot_path）。

- [ ] **Step 2: 新建迁移**

```python
"""0008_vision_trace: 视觉任务链路 trace_id

``VisionResultService.ingest`` 在入库时补记一条 ``source=vision_task`` 的
Trace；任务行保存 trace_id 供前端跳转。只加一列，不改既有数据。
"""

from alembic import op
import sqlalchemy as sa

revision = "0008_vision_trace"
down_revision = "0007_device_adapter"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("vision_tasks", sa.Column("trace_id", sa.String(32), nullable=True))


def downgrade() -> None:
    op.drop_column("vision_tasks", "trace_id")
```

- [ ] **Step 3: 模型与 schema**

`backend/app/models/vision.py` 的 `VisionTask` 在 `finished_at` 附近增加：

```python
    trace_id: Mapped[str | None] = mapped_column(String(32))
```

`backend/app/schemas/vision.py` 的 `VisionTaskOut` 增加：

```python
    trace_id: str | None = None
```

- [ ] **Step 4: 新建 `backend/app/services/vision_trace.py`**

```python
"""视觉任务链路 Trace：一条 trace，四段 span。

时间全部取自任务行与远端状态；OBS 关闭时 Tracer 返回 NullTrace，
``trace_id`` 为空，调用方不落库、前端隐藏入口。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.observability import get_tracer

UPLOAD = "vision.upload"
INFERENCE = "vision.inference"
EVENTS = "vision.events"
TRIGGER = "vision.trigger"


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


class VisionTaskTrace:
    """把一次视觉任务的四个阶段补记到既有 Trace 体系。"""

    def __init__(self, task, remote_state: dict[str, Any]) -> None:
        self.task = task
        self.remote = remote_state or {}
        self._trace = None
        self._created = _as_datetime(getattr(task, "created_at", None)) or datetime.now(
            timezone.utc
        )
        self._inference_start = (
            _as_datetime(self.remote.get("started_at"))
            or _as_datetime(getattr(task, "started_at", None))
            or self._created
        )
        self._inference_end = (
            _as_datetime(self.remote.get("finished_at"))
            or _as_datetime(getattr(task, "finished_at", None))
            or self._inference_start
        )

    @property
    def trace_id(self) -> str | None:
        return (getattr(self._trace, "trace_id", "") or "") or None

    def start(self) -> str | None:
        self._trace = get_tracer().start_trace(
            f"vision.task.{self.task.task_uid}",
            source="vision_task",
            start_time=self._created,
            input={
                "task_uid": self.task.task_uid,
                "video_filename": self.task.video_filename,
                "file_size_bytes": self.task.file_size_bytes,
            },
        )
        trace_id = self.trace_id
        if trace_id is None:
            return None
        self.task.trace_id = trace_id
        self.stage(
            UPLOAD,
            self._created,
            _as_datetime(getattr(self.task, "dispatched_at", None)) or self._inference_start,
            output={"video_sha256": self.task.video_sha256},
        )
        model = self.remote.get("model") or {}
        self.stage(
            INFERENCE,
            self._inference_start,
            self._inference_end,
            output={
                "processed_frames": self.remote.get("processed_frames"),
                "detection_count": self.remote.get("detection_count"),
                "model_version": model.get("model_version"),
                "device": model.get("device"),
            },
        )
        return trace_id

    def stage(
        self,
        name: str,
        start: datetime,
        end: datetime,
        *,
        output: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        if self.trace_id is None:
            return
        span = get_tracer().start_span(name, "vision", start_time=start)
        if output is not None:
            span.set_output(output)
        if meta:
            span.set_meta(**meta)
        if error is not None:
            span.set_error("vision_stage_failed", error)
        span.finish("failed" if error is not None else "succeeded", end_time=end)

    def close(self, status: str = "succeeded") -> None:
        if self._trace is None:
            return
        self._trace.close(status, end_time=datetime.now(timezone.utc))
```

- [ ] **Step 5: ingest 接入 Trace**

`backend/app/services/vision_result_service.py` 导入：

```python
from app.services.vision_trace import EVENTS, TRIGGER, VisionTaskTrace
```

在 `ingest()` 的 `storage = VisionStorage(...)` 之后、`try: artifact = self._read_verified(...)` 之前：

```python
        trace = None
        if task.trace_id is None:
            trace = VisionTaskTrace(task, remote_state)
            trace.start()

        try:
            artifact = self._read_verified(task, remote_state, storage)
            frames = artifact["frames"]
        except _ARTIFACT_ERRORS as exc:
            if trace is not None:
                trace.close("failed")
            await self._mark_failed(task, exc)
            raise
```

事件阶段（`created_events = await ...generate(...)` 与紧随其后的 `commit` 之后）：

```python
        events_started = datetime.now(timezone.utc)
        created_events = await vision_event_service.generate(self.session, task, artifact)
        if created_events > 0 or event_count == 0:
            result.event_count = created_events
        await self.session.commit()
        if trace is not None:
            trace.stage(
                EVENTS,
                events_started,
                datetime.now(timezone.utc),
                output={
                    "created_events": created_events,
                    "event_count": int(result.event_count or 0),
                },
            )
```

注意：`events_started` 必须在 `generate` 之前取，顺序不能反。

触发阶段把结尾改为：

```python
        trigger_started = datetime.now(timezone.utc)
        await self._trigger(task, result)
        if trace is not None:
            trace.stage(
                TRIGGER,
                trigger_started,
                datetime.now(timezone.utc),
                output={"trigger_status": result.trigger_status},
                meta={"workflow_run_id": result.workflow_run_id},
            )
            trace.close("succeeded")
        return result
```

`_trigger` 之后其余异常不必额外捕获：artifact 已在前面处理；联动异常被 `_trigger` 自己收敛。

- [ ] **Step 6: 运行迁移与相关测试**

```bash
cd backend
TEST_DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
OBS_ENABLED=false F:/Anaconda_env/edgepilot/python.exe -m pytest \
  tests/integration/test_vision_trace.py \
  tests/integration/test_vision_api.py \
  tests/integration/test_vision_completion.py -q
```
Expected: 全绿（视觉 API 36 + 完成 10 + Trace 3）。

- [ ] **Step 7: 同步 schema 清单**

`backend/tests/integration/test_schema_manifest.py` 的 `EXPECTED_COLUMNS` 增加：

```python
    "vision_tasks": {"trace_id"},
```

- [ ] **Step 8: 提交**

```bash
git add backend/migrations/versions/0008_vision_trace.py backend/app/models/vision.py \
  backend/app/schemas/vision.py backend/app/services/vision_trace.py \
  backend/app/services/vision_result_service.py backend/tests/integration/test_schema_manifest.py
git commit -m "feat(vision): 视觉任务补记链路 Trace 与 trace_id"
```

---

### Task 7: 单任务删除 API

**Files:**
- Modify: `backend/app/services/vision_cleanup_service.py:56-160`
- Modify: `backend/app/api/v1/vision.py:1-60, 540-600`
- Test: `backend/tests/integration/test_vision_cleanup.py`（5 个红用例）

**Interfaces:**
- Consumes: Task 6 之前的清理服务既有行为
- Produces: `VisionCleanupService.purge_task(task, *, actor) -> int`；`DELETE /api/v1/vision/tasks/{task_uid}`

- [ ] **Step 1: 运行红测试**

```bash
cd backend
TEST_DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
OBS_ENABLED=false F:/Anaconda_env/edgepilot/python.exe -m pytest tests/integration/test_vision_cleanup.py -q
```
Expected: 5 failed（DELETE 405）。

- [ ] **Step 2: 清理服务增加公共方法**

`VisionCleanupService` 的 `run()` 之前：

```python
    async def purge_task(self, task: VisionTask, *, actor: str) -> int:
        """删除单个任务的文件并保留摘要；语义与批量清理完全一致。"""
        now = datetime.now(timezone.utc)
        return await self._cleanup_task(
            task, now=now, dry_run=False, purge_db=False, actor=actor
        )
```

- [ ] **Step 3: 新增 DELETE 路由**

`backend/app/api/v1/vision.py` 导入：

```python
from app.services.vision_cleanup_service import CLEANUP_ACTION, VisionCleanupService
```

在 `retry_vision_task` 之后加入：

```python
@router.delete("/tasks/{task_uid}")
async def delete_vision_task(
    task_uid: str,
    user: User = Depends(require_role("admin")),
    session: AsyncSession = Depends(get_db),
) -> dict:
    """删除单个任务：删视频/artifact/截图，保留摘要并写审计。"""
    settings = get_settings()
    repo = VisionRepo(session)
    task = await repo.get_task(user.tenant_id, task_uid, for_update=True)
    if task is None:
        raise NotFound("任务不存在", detail={"reason": "task_not_found"})
    if task.status in ("pending", "running"):
        raise Conflict("任务运行中，请先取消", detail={"reason": "task_running"})

    storage = _storage()
    result = await repo.get_result(user.tenant_id, task.id, for_update=True)
    job_dir = storage.jobs_root / task.task_uid
    if result is not None and result.purged_at is not None and not job_dir.exists():
        return ok(
            {
                "task_uid": task.task_uid,
                "deleted_files": 0,
                "already_purged": True,
                "purged_at": result.purged_at.isoformat(),
                "audit_action": CLEANUP_ACTION,
            }
        )

    deleted = await VisionCleanupService(
        session, str(settings.vision_storage_root)
    ).purge_task(task, actor=user.email)
    result = await repo.get_result(user.tenant_id, task.id)
    return ok(
        {
            "task_uid": task.task_uid,
            "deleted_files": deleted,
            "already_purged": False,
            "purged_at": result.purged_at.isoformat() if result and result.purged_at else None,
            "audit_action": CLEANUP_ACTION,
        }
    )
```

- [ ] **Step 4: 运行清理测试**

```bash
cd backend
TEST_DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
OBS_ENABLED=false F:/Anaconda_env/edgepilot/python.exe -m pytest tests/integration/test_vision_cleanup.py -q
```
Expected: 14 passed（既有 9 + 新增 5）。

- [ ] **Step 5: 提交**

```bash
git add backend/app/services/vision_cleanup_service.py backend/app/api/v1/vision.py
git commit -m "feat(vision): 新增单任务删除接口"
```

---

### Task 8: 默认置信度对齐 0.6

**Files:**
- Modify: `backend/app/core/config.py:82`
- Modify: `vision-service/app/config.py:79`
- Test: `backend/tests/integration/test_vision_upload.py::test_upload_defaults_conf_threshold_to_point_six`

**Interfaces:**
- Produces: 未传 `conf_threshold` 时 DB 与派发参数均为 0.6

- [ ] **Step 1: 运行红测试**

```bash
cd backend
TEST_DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
OBS_ENABLED=false F:/Anaconda_env/edgepilot/python.exe -m pytest \
  tests/integration/test_vision_upload.py::test_upload_defaults_conf_threshold_to_point_six -q
```
Expected: 1 failed（实际 0.25）。

- [ ] **Step 2: 改两个默认值**

`backend/app/core/config.py`：

```python
    vision_default_conf: float = 0.6
```

`vision-service/app/config.py`：

```python
    default_conf: float = 0.6
```

- [ ] **Step 3: 运行上传与配置测试**

```bash
cd backend
TEST_DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
OBS_ENABLED=false F:/Anaconda_env/edgepilot/python.exe -m pytest tests/integration/test_vision_upload.py -q

cd ../vision-service
./.venv/Scripts/python.exe -m pytest tests/test_config_model.py tests/test_inference_units.py -q
```
Expected: 两个文件全绿。

- [ ] **Step 4: 提交**

```bash
git add backend/app/core/config.py vision-service/app/config.py
git commit -m "feat(vision): 默认置信度对齐 person 事件阈值 0.6"
```

---

### Task 9: 文档同步与全量回归

**Files:**
- Modify: `README.md`、`README.en.md`（Known boundaries：截图证据、视觉 Trace、DELETE、默认 0.6）
- Modify: `docs/api.md`（DELETE 路由、`trace_id`、快照根说明）
- Modify: `docs/er.md`（`vision_tasks.trace_id`、迁移链 0008）
- Modify: `docs/specs/2026-11-26-edgepilot-vision-delivery.md` §10（把「推理任务本身不建 trace」「HTTP 不暴露清理接口」改为现状）
- Test: 全量后端 + 视觉服务

**Interfaces:**
- 无新增接口；只同步描述与测试数字。

- [ ] **Step 1: 更新 README 的 Known boundaries / Vision 段**

在 `README.md` 与 `README.en.md` 的 Known boundaries 增加：

- 视觉事件截图来自 vision-service 的 evidence JPEG（person ≥0.6、上限 200/任务）；
- 视觉任务在完成入库时补记一条 `vision_task` Trace，工作流/Agent 仍各自独立并可互跳；
- `DELETE /vision/tasks/{uid}` 删除文件但保留任务摘要；
- 状态值 `running` 等价于需求文档中的 `processing`；
- 默认置信度为 0.6。

- [ ] **Step 2: 更新 API 与 ER 文档**

`docs/api.md` 增加 DELETE 路由、错误码 `task_running`、`trace_id` 字段与快照根说明。
`docs/er.md` 增加 `vision_tasks.trace_id` 与迁移 `0008_vision_trace`。

- [ ] **Step 3: 更新视觉交付文档的边界表**

`docs/specs/2026-11-26-edgepilot-vision-delivery.md` §10.2：
- 删除「推理任务本身不建 trace」的表述，改为「入库时补记四段 Trace」；
- 把「HTTP 不暴露清理接口」改为「单任务 DELETE 由 admin 触发，批量仍走脚本」。

- [ ] **Step 4: 全量测试**

```bash
cd backend
TEST_DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
DATABASE_URL="postgresql+asyncpg://edgepilot:edgepilot@localhost:16432/edgepilot_test" \
OBS_ENABLED=false F:/Anaconda_env/edgepilot/python.exe -m pytest -q

cd ../vision-service
./.venv/Scripts/python.exe -m pytest -q
```
Expected: 后端与视觉服务全部通过；若出现与本次改动无关的既有失败，先记录在最终报告，不要顺手改无关模块。

- [ ] **Step 5: 提交**

```bash
git add README.md README.en.md docs/api.md docs/er.md \
  docs/specs/2026-11-26-edgepilot-vision-delivery.md
git commit -m "docs(vision): 同步闭环补齐后的能力与边界"
```

---

## 最终验收清单

- [ ] `vision-service`：`test_evidence.py` 4 passed；`test_inference_units.py` 12 passed；`test_standardize.py` 7 passed。
- [ ] `backend`：`test_vision_trace.py` 3 passed；`test_vision_cleanup.py` 14 passed；`test_events_api.py` 7 passed；`test_vision_completion.py` 10 passed；`test_vision_upload.py` 21 passed；`test_vision_api.py` 37 passed；`test_tracer_timestamps.py` 3 passed；`test_vision_rules_events.py` 16 passed。
- [ ] 迁移链到 `0008_vision_trace`；`test_schema_manifest` 全绿。
- [ ] 未改前端；前端深链/缩略图/删除入口留待下一轮。
- [ ] 未引入 Mock 检测；证据文件来自真实帧。
