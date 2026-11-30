from __future__ import annotations

from pathlib import Path

import pytest

from app.inference import InferenceError, JobCancelled, JobSpec, YoloEngine, probe_video
from fakes import (
    FakeRegistry,
    install_fake_cv2,
    make_settings,
    person_detection,
    write_video,
)


def _engine(tmp_path, monkeypatch, capture: dict, settings: dict | None = None) -> YoloEngine:
    install_fake_cv2(monkeypatch, **capture)
    return YoloEngine(FakeRegistry(), make_settings(tmp_path, **(settings or {})))


def _run(engine: YoloEngine, video, params: dict | None = None, cancelled=None):
    return engine.run(
        JobSpec(
            task_uid="task-unit",
            video_path=str(video),
            filename="clip.mp4",
            params=params or {"conf_threshold": 0.25},
        ),
        lambda _p, _m: None,
        cancelled or (lambda: False),
    )


def test_pts_drives_timestamps(tmp_path, monkeypatch):
    video = write_video(tmp_path / "clip.mp4")
    engine = _engine(
        tmp_path, monkeypatch, {"frame_count": 5, "fps": 25.0, "pts": [0, 40, 80, 120, 160]}
    )
    artifact = _run(engine, video)
    assert [frame["timestamp_ms"] for frame in artifact["frames"]] == [0, 40, 80, 120, 160]
    assert artifact["video"]["timestamp_source"] == "pts"


def test_zero_pts_falls_back_to_fps(tmp_path, monkeypatch):
    video = write_video(tmp_path / "clip.mp4")
    engine = _engine(
        tmp_path, monkeypatch, {"frame_count": 5, "fps": 25.0, "pts": [0, 0, 0, 0, 0]}
    )
    artifact = _run(engine, video)
    assert [frame["timestamp_ms"] for frame in artifact["frames"]] == [0, 40, 80, 120, 160]
    assert artifact["video"]["timestamp_source"] == "fps"


def test_target_samples_drives_stride(tmp_path, monkeypatch):
    video = write_video(tmp_path / "clip.mp4")
    engine = _engine(tmp_path, monkeypatch, {"fps": 30.0, "frame_count": 2700})
    artifact = _run(engine, video, params={"target_samples": 900})
    assert artifact["video"]["sampled_every_n_frames"] == 3
    assert artifact["video"]["processed_frames"] == 900
    assert artifact["frames"][0]["frame_id"] == 0
    assert artifact["frames"][1]["frame_id"] == 3


def test_hard_frame_cap_rejects_unknown_frame_count(tmp_path, monkeypatch):
    video = write_video(tmp_path / "clip.mp4")
    engine = _engine(
        tmp_path,
        monkeypatch,
        {"fps": 25.0, "frame_count": 0, "read_frames": 10},
        settings={"max_samples": 3},
    )
    with pytest.raises(InferenceError) as excinfo:
        _run(engine, video)
    assert excinfo.value.code == "frame_limit_exceeded"


def test_video_too_long_is_rejected(tmp_path, monkeypatch):
    video = write_video(tmp_path / "clip.mp4")
    engine = _engine(tmp_path, monkeypatch, {"fps": 30.0, "frame_count": 900 * 30 + 1})
    with pytest.raises(InferenceError) as excinfo:
        _run(engine, video)
    assert excinfo.value.code == "video_too_long"


def test_probe_returns_real_metadata(tmp_path, monkeypatch):
    video = write_video(tmp_path / "clip.mp4")
    install_fake_cv2(
        monkeypatch, fps=25.0, frame_count=250, width=1280, height=720
    )
    info = probe_video(video, make_settings(tmp_path), FakeRegistry())
    assert info["width"] == 1280
    assert info["height"] == 720
    assert info["fps"] == 25.0
    assert info["frame_count"] == 250
    assert info["duration_ms"] == 10000
    assert info["duration_known"] is True
    assert info["model_name"] == "yolo11n"
    assert info["model_version"].startswith("yolo11n-")


def test_file_too_large_is_rejected(tmp_path, monkeypatch):
    video = write_video(tmp_path / "clip.mp4", size=100)
    install_fake_cv2(monkeypatch, frame_count=10)
    with pytest.raises(InferenceError) as excinfo:
        probe_video(video, make_settings(tmp_path, max_file_bytes=16), FakeRegistry())
    assert excinfo.value.code == "file_too_large"


def test_empty_file_is_rejected(tmp_path, monkeypatch):
    video = write_video(tmp_path / "clip.mp4", size=0)
    install_fake_cv2(monkeypatch, frame_count=10)
    with pytest.raises(InferenceError) as excinfo:
        probe_video(video, make_settings(tmp_path), FakeRegistry())
    assert excinfo.value.code == "empty_video"


def test_cancelled_before_first_frame(tmp_path, monkeypatch):
    video = write_video(tmp_path / "clip.mp4")
    engine = _engine(tmp_path, monkeypatch, {"frame_count": 10})
    with pytest.raises(JobCancelled):
        _run(engine, video, cancelled=lambda: True)


def test_empty_video_without_readable_frames(tmp_path, monkeypatch):
    video = write_video(tmp_path / "clip.mp4")
    engine = _engine(tmp_path, monkeypatch, {"frame_count": 0})
    with pytest.raises(InferenceError) as excinfo:
        _run(engine, video)
    assert excinfo.value.code == "empty_video"


# ---------------------------------------------------------------- 证据截图


class _FakeEvidence:
    """记录调用并只对指定帧返回路径；stats 由引擎写进 artifact summary。"""

    def __init__(self, written_ids: set[int], *, truncated: bool = False) -> None:
        from app.evidence import EvidenceStats

        self.written_ids = written_ids
        self.calls: list[tuple[Path, int, int]] = []
        self.stats = EvidenceStats(written=len(written_ids), truncated=truncated)

    def write(self, job_dir, frame_id, frame, detections):
        self.calls.append((Path(job_dir), int(frame_id), len(detections)))
        if int(frame_id) in self.written_ids:
            return f"evidence/frame-{int(frame_id):08d}.jpg"
        return None


def test_engine_attaches_evidence_only_for_written_frames(tmp_path, monkeypatch):
    video = write_video(tmp_path / "clip.mp4")
    install_fake_cv2(monkeypatch, frame_count=4, fps=25.0)
    settings = make_settings(tmp_path, evidence_enabled=True, evidence_max=10)
    writer = _FakeEvidence({0, 2}, truncated=True)
    registry = FakeRegistry(
        lambda index: [person_detection(0.9 if index in (0, 2) else 0.5)]
    )

    artifact = _run(YoloEngine(registry, settings, evidence_writer=writer), video)

    assert [frame.get("evidence") for frame in artifact["frames"]] == [
        "evidence/frame-00000000.jpg",
        None,
        "evidence/frame-00000002.jpg",
        None,
    ]
    assert artifact["summary"]["evidence"] == {
        "written": 2,
        "truncated": True,
        "conf": 0.6,
    }
    # 引擎把每一帧都交给 writer 判定；写不写由 writer 的阈值/上限决定。
    assert [call[1] for call in writer.calls] == [0, 1, 2, 3]
    assert writer.calls[0][0] == settings.jobs_dir / "task-unit"


def test_engine_omits_evidence_when_disabled(tmp_path, monkeypatch):
    video = write_video(tmp_path / "clip.mp4")
    install_fake_cv2(monkeypatch, frame_count=2, fps=25.0)
    settings = make_settings(tmp_path, evidence_enabled=False)

    artifact = _run(YoloEngine(FakeRegistry(), settings), video)

    assert all("evidence" not in frame for frame in artifact["frames"])
    assert "evidence" not in artifact["summary"]


def test_run_self_builds_evidence_writer_when_enabled(tmp_path, monkeypatch):
    """不注入 writer 时，引擎按 settings 自行构造 EvidenceWriter 并逐帧调用。"""
    from app import inference as inference_module
    from app.evidence import EvidenceStats

    constructed: list[object] = []
    writes: list[int] = []

    class SpyEvidenceWriter:
        def __init__(self, settings):
            constructed.append(settings)
            self._settings = settings

        def write(self, job_dir, frame_id, frame, detections):
            writes.append(frame_id)
            return None

        @property
        def stats(self):
            return EvidenceStats(written=0, truncated=False)

    monkeypatch.setattr(inference_module, "EvidenceWriter", SpyEvidenceWriter)

    video = write_video(tmp_path / "clip.mp4")
    install_fake_cv2(monkeypatch, frame_count=4, fps=25.0)
    settings = make_settings(tmp_path, evidence_enabled=True)
    engine = YoloEngine(FakeRegistry(), settings)

    artifact = _run(engine, video)

    assert constructed == [settings]
    assert writes == [0, 1, 2, 3]
    assert artifact["summary"]["evidence"] == {
        "written": 0,
        "truncated": False,
        "conf": settings.evidence_conf,
    }


def test_empty_params_fall_back_to_settings_default_conf(tmp_path, monkeypatch):
    """params 为空时 artifact 记录 settings.default_conf（0.6），而非上传默认 0.25。"""
    video = write_video(tmp_path / "clip.mp4")
    install_fake_cv2(monkeypatch, frame_count=2, fps=25.0)
    engine = YoloEngine(FakeRegistry(), make_settings(tmp_path))

    artifact = engine.run(
        JobSpec(
            task_uid="task-default-conf",
            video_path=str(video),
            filename="clip.mp4",
            params={},
        ),
        lambda _p, _m: None,
        lambda: False,
    )

    assert artifact["params"]["conf_threshold"] == 0.6
