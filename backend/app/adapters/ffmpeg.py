from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction

from app.adapters.base import AdapterError, Frame, ProbeResult

# 单次 ffprobe/ffmpeg 调用的硬超时（秒）。BaseDriver._guard 的 asyncio.timeout 只能取消协程，
# 无法终止运行在线程里的子进程，因此这里必须有独立兜底。
PROCESS_TIMEOUT_S = 15


@dataclass(frozen=True)
class ProcResult:
    returncode: int
    stdout: bytes
    stderr: bytes


Runner = Callable[[list[str]], ProcResult]


def run_process(cmd: list[str]) -> ProcResult:
    """同步执行子进程；超时统一折算为 returncode=124，交给 classify_failure 归类。"""
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=PROCESS_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return ProcResult(returncode=124, stdout=b"", stderr=b"timeout")
    return ProcResult(proc.returncode, proc.stdout, proc.stderr)


def classify_failure(stderr: bytes) -> AdapterError:
    text = stderr.decode("utf-8", "replace").lower()
    if "401" in text or "unauthorized" in text or "authentication" in text:
        return AdapterError("probe_auth_failed", text[-200:])
    if any(token in text for token in ("connection refused", "no route", "timed out",
                                       "timeout", "network is unreachable", "could not connect")):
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
        # "0/0" 或非法表达式都视为帧率未知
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
