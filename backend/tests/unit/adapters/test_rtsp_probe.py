import json
import subprocess

import pytest

from app.adapters.base import AdapterError, ConnectionConfig
from app.adapters.ffmpeg import ProcResult, classify_failure, run_process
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
    (b"401", "probe_auth_failed"),
    (b"Connection refused", "probe_unreachable"),
    (b"No route to host", "probe_unreachable"),
    (b"Name or service not known", "probe_unreachable"),
    (b"Temporary failure in name resolution", "probe_unreachable"),
    (b"Connection reset", "probe_unreachable"),
    (b"Connection reset by peer", "probe_unreachable"),
    (b"failed to resolve hostname 'nope.local'", "probe_unreachable"),
    (b"nodename nor servname provided", "probe_unreachable"),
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


@pytest.mark.parametrize("stderr", [
    b"failed to open Channels/401",
    b"connect to port 4010 failed",
    b"DESCRIBE took 401ms",
])
async def test_probe_bare_401_number_is_not_auth_failure(stderr):
    driver = RtspDriver(runner=_runner(ProcResult(1, b"", stderr)))
    with pytest.raises(AdapterError) as exc:
        await driver.probe(_cfg())
    assert exc.value.code == "codec_unsupported"


async def test_probe_timeout_query_param_is_not_unreachable():
    driver = RtspDriver(runner=_runner(ProcResult(1, b"", b"rtsp://cam/main?timeout=30")))
    with pytest.raises(AdapterError) as exc:
        await driver.probe(_cfg())
    assert exc.value.code == "codec_unsupported"


async def test_probe_ffmpeg_not_found_is_codec_unsupported(monkeypatch):
    def fake_run(cmd, capture_output=True, timeout=None):
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(AdapterError) as exc:
        await RtspDriver().probe(_cfg())
    assert exc.value.code == "codec_unsupported"


def test_run_process_maps_missing_binary_to_code_127(monkeypatch):
    def fake_run(cmd, capture_output=True, timeout=None):
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert run_process(["ffprobe"]) == ProcResult(127, b"", b"ffmpeg not found")


def test_run_process_reraises_other_os_errors(monkeypatch):
    def fake_run(cmd, capture_output=True, timeout=None):
        raise PermissionError(13, "Permission denied", cmd[0])

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(PermissionError):
        run_process(["ffprobe"])


@pytest.mark.parametrize("stderr, code", [
    (b"host not found", "probe_unreachable"),
    (b"ffmpeg: command not found", "codec_unsupported"),
])
async def test_probe_distinguishes_host_not_found_from_binary_not_found(stderr, code):
    driver = RtspDriver(runner=_runner(ProcResult(1, b"", stderr)))
    with pytest.raises(AdapterError) as exc:
        await driver.probe(_cfg())
    assert exc.value.code == code


@pytest.mark.parametrize("stderr, returncode, code", [
    (b"method DESCRIBE failed: 404 Not Found", 1, "protocol_error"),
    (b"method DESCRIBE failed: 403 Forbidden", 1, "probe_auth_failed"),
    (b"ffmpeg: command not found", 1, "codec_unsupported"),
    (b"anything at all", 127, "codec_unsupported"),
])
def test_classify_failure_handles_protocol_auth_and_missing_binary(stderr, returncode, code):
    err = classify_failure(stderr, returncode)
    assert err.code == code


def test_classify_failure_404_keeps_raw_stderr_and_not_install_hint():
    err = classify_failure(b"method DESCRIBE failed: 404 Not Found", 1)
    assert "404 Not Found" in err.message
    assert "未安装" not in err.message


def test_classify_failure_missing_binary_message():
    err = classify_failure(b"whatever", 127)
    assert err.message == "ffmpeg/ffprobe 未安装"


async def test_probe_non_numeric_bitrate_and_missing_frame_rate():
    payload = json.dumps({"streams": [{"codec_type": "video", "width": 640, "height": 360,
                                       "codec_name": "h264", "avg_frame_rate": "",
                                       "bit_rate": "N/A"}]}).encode()
    driver = RtspDriver(runner=_runner(ProcResult(0, payload, b"")))
    result = await driver.probe(_cfg())
    assert result.fps is None
    assert result.bitrate is None


async def test_probe_missing_frame_rate_is_none_not_zero():
    payload = json.dumps({"streams": [{"codec_type": "video", "width": 640, "height": 360,
                                       "codec_name": "h264"}]}).encode()
    driver = RtspDriver(runner=_runner(ProcResult(0, payload, b"")))
    result = await driver.probe(_cfg())
    assert result.fps is None


@pytest.mark.parametrize("rate", ["0/0", "not-a-rate"])
async def test_probe_invalid_frame_rate_gives_none(rate):
    payload = json.dumps({"streams": [{"codec_type": "video", "width": 640, "height": 360,
                                       "codec_name": "h264", "avg_frame_rate": rate}]}).encode()
    driver = RtspDriver(runner=_runner(ProcResult(0, payload, b"")))
    result = await driver.probe(_cfg())
    assert result.fps is None
    assert result.bitrate is None


def test_run_process_maps_subprocess_timeout_to_code_124(monkeypatch):
    def fake_run(cmd, capture_output=True, timeout=None):
        assert timeout == 15
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert run_process(["ffprobe", "-v", "error"]) == ProcResult(124, b"", b"timeout")


async def test_probe_subprocess_timeout_is_unreachable(monkeypatch):
    def fake_run(cmd, capture_output=True, timeout=None):
        raise subprocess.TimeoutExpired(cmd, timeout or 15)

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(AdapterError) as exc:
        await RtspDriver().probe(_cfg())
    assert exc.value.code == "probe_unreachable"
