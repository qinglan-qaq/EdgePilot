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
