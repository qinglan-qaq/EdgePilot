from __future__ import annotations

import json
import re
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
    """同步执行子进程；超时与可执行文件缺失统一折算为固定 returncode，交给 classify_failure 归类。"""
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=PROCESS_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return ProcResult(returncode=124, stdout=b"", stderr=b"timeout")
    except FileNotFoundError:
        # 可执行文件不存在（ffmpeg/ffprobe 未安装）。其他 OSError（PermissionError/ENOEXEC 等）
        # 继续抛出，由 BaseDriver._guard 归为 protocol_error，避免谎报「未安装」。
        return ProcResult(returncode=127, stdout=b"", stderr=b"ffmpeg not found")
    return ProcResult(proc.returncode, proc.stdout, proc.stderr)


# 认证失败只认明确的 401/403 或短语：负向环视排除 Channels/401、端口 4010、401ms 等。
_AUTH_RE = re.compile(r"(?<![/\w])40[13](?!\w)|unauthorized|forbidden|authentication")
# 404 / not found 是端点或路径问题，不能谎报成「ffmpeg 未安装」。
_NOT_FOUND_RE = re.compile(r"(?<![/\w])404(?!\w)|not found")
# 二进制缺失只认 shell 的 command not found；裸 not found 交给上面的 404 分支。
_BINARY_MISSING = "command not found"
# timeout 作为独立单词出现，但排除 timeout=30 这类 URL 查询参数。
_TIMEOUT_RE = re.compile(r"\btimeout\b(?!\s*=)")
_UNREACHABLE_TOKENS = (
    "connection refused", "no route", "timed out", "network is unreachable",
    "could not connect", "name or service not known",
    "temporary failure in name resolution", "connection reset", "host not found",
    # DNS 解析失败（ffprobe 9.x 对不可解析主机名输出 failed to resolve hostname）
    "failed to resolve hostname", "failed to resolve",
    "nodename nor servname", "name resolution",
)


def classify_failure(stderr: bytes, returncode: int | None = None) -> AdapterError:
    raw = stderr.decode("utf-8", "replace")
    text = raw.lower()
    # 二进制缺失优先：只有 127 或 shell 的 command not found 才算「未安装」。
    if returncode == 127 or _BINARY_MISSING in text:
        return AdapterError("codec_unsupported", "ffmpeg/ffprobe 未安装")
    if returncode == 124:
        return AdapterError("probe_unreachable", text[-200:])
    if _AUTH_RE.search(text):
        return AdapterError("probe_auth_failed", text[-200:])
    # 网络类失败先于 not-found 判断，避免 "host not found" 被误归为端点不存在。
    if _TIMEOUT_RE.search(text) or any(token in text for token in _UNREACHABLE_TOKENS):
        return AdapterError("probe_unreachable", text[-200:])
    if _NOT_FOUND_RE.search(text):
        # 原始 stderr 更利于排障；不能替换成「ffmpeg 未安装」。
        return AdapterError("protocol_error", raw[-200:])
    return AdapterError("codec_unsupported", text[-200:])


def _as_int(value: object) -> int | None:
    """bit_rate 可能是 "N/A"/"unknown" 等非数字，解析失败降为 None 而不是抛 ValueError。"""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def probe_stream(runner: Runner, endpoint: str, *, binary: str = "ffprobe") -> ProbeResult:
    cmd = [binary, "-v", "error", "-print_format", "json",
           "-show_streams", "-show_format", endpoint]
    proc = runner(cmd)
    if proc.returncode != 0:
        raise classify_failure(proc.stderr, proc.returncode)
    payload = json.loads(proc.stdout.decode("utf-8"))
    stream = next((s for s in payload.get("streams", []) if s.get("codec_type") == "video"), None)
    if stream is None:
        raise AdapterError("codec_unsupported", "没有视频流")
    rate = stream.get("avg_frame_rate")
    fps = None
    if rate:
        try:
            fps = float(Fraction(rate))
        except (ValueError, ZeroDivisionError):
            # "0/0" 或非法表达式都视为帧率未知
            fps = None
    bitrate = payload.get("format", {}).get("bit_rate") or stream.get("bit_rate")
    return ProbeResult(ok=True, condition="ok", width=stream.get("width"),
                       height=stream.get("height"), codec=stream.get("codec_name"),
                       fps=fps, bitrate=_as_int(bitrate))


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
