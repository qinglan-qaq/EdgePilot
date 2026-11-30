"""证据截图契约（TDD red 阶段）。

设计来源：``docs/specs/2026-12-01-vision-closed-loop-design.md`` §5.1、§13.1。

关注点只有四个，全部在 ``EvidenceWriter`` 的公共接缝上：

1. 只有命中 person 阈值（默认 0.6）的帧才落盘，路径是
   ``evidence/frame-XXXXXXXX.jpg``；
2. JPEG 能被独立解码器读回，且画面确实被画过框（纯色源帧 → 非均匀输出）；
3. 达到单任务上限后停止写并置 ``stats.truncated``；
4. 写盘失败只降级（返回 ``None``），绝不向推理抛异常。
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

from fakes import make_settings


def _solid_frame(width: int = 64, height: int = 48) -> np.ndarray:
    """纯色 BGR 帧：编码后应非常均匀，任何绘制都会明显抬高标准差。"""
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[:, :] = (40, 80, 120)
    return frame


def _detection(
    *,
    class_name: str = "person",
    confidence: float = 0.9,
    bbox: dict[str, float] | None = None,
) -> dict:
    return {
        "class_id": 0 if class_name == "person" else 2,
        "class_name": class_name,
        "confidence": confidence,
        "bbox": bbox or {"x1": 8.0, "y1": 6.0, "x2": 40.0, "y2": 40.0},
    }


def _writer(tmp_path: Path, **overrides):
    # 延迟导入：模块尚未实现时，失败点落在用例内部而不是整个文件收集阶段。
    from app.evidence import EvidenceWriter

    return EvidenceWriter(make_settings(tmp_path, **overrides))


def test_qualified_person_is_written_with_deterministic_relative_path(tmp_path):
    writer = _writer(tmp_path, evidence_conf=0.6)
    job_dir = tmp_path / "jobs" / "task-1"

    path = writer.write(job_dir, 7, _solid_frame(), [_detection(confidence=0.75)])

    assert path == "evidence/frame-00000007.jpg"
    saved = job_dir / path
    assert saved.is_file()
    assert saved.read_bytes().startswith(b"\xff\xd8\xff")

    decoded = cv2.imdecode(np.frombuffer(saved.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    assert decoded is not None
    assert decoded.shape[:2] == (48, 64)
    # 源帧是纯色；解码后仍接近纯色说明没有画框。
    assert float(decoded.std()) > 5.0


def test_non_person_or_below_threshold_is_skipped(tmp_path):
    writer = _writer(tmp_path, evidence_conf=0.6)
    job_dir = tmp_path / "jobs" / "task-2"

    assert writer.write(job_dir, 1, _solid_frame(), [_detection(confidence=0.59)]) is None
    assert (
        writer.write(job_dir, 2, _solid_frame(), [_detection(class_name="car", confidence=0.99)])
        is None
    )
    evidence_dir = job_dir / "evidence"
    assert not evidence_dir.exists() or not any(evidence_dir.iterdir())
    assert writer.stats.written == 0


def test_cap_stops_writing_and_flags_truncated(tmp_path):
    writer = _writer(tmp_path, evidence_conf=0.6, evidence_max=2)
    job_dir = tmp_path / "jobs" / "task-3"

    paths = [
        writer.write(job_dir, frame_id, _solid_frame(), [_detection()])
        for frame_id in range(4)
    ]

    assert paths[0] == "evidence/frame-00000000.jpg"
    assert paths[1] == "evidence/frame-00000001.jpg"
    assert paths[2] is None
    assert paths[3] is None
    assert writer.stats.written == 2
    assert writer.stats.truncated is True
    assert len(list((job_dir / "evidence").glob("*.jpg"))) == 2


def test_write_failure_degrades_without_raising(tmp_path):
    writer = _writer(tmp_path)
    job_dir = tmp_path / "jobs" / "task-4"
    job_dir.mkdir(parents=True)
    # 用普通文件占住 evidence 目录名，逼 mkdir 失败。
    (job_dir / "evidence").write_text("not a directory", encoding="utf-8")

    assert writer.write(job_dir, 5, _solid_frame(), [_detection()]) is None
    assert writer.stats.written == 0
